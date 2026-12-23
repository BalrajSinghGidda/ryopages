"""EPUB parsing for Ryopages, stdlib only.

An EPUB is a zip of XHTML/CSS/images.  This module reads the
container/OPF metadata, spine and table of contents (EPUB3 nav with
EPUB2 NCX fallback), extracts the book to a cache directory so
WebKit can load chapters with relative resources intact, and pulls
plain chapter text for search.
"""

import hashlib
import posixpath
import re
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlparse
from xml.etree import ElementTree as ET

import os


def cache_dir() -> Path:
    value = os.environ.get("XDG_CACHE_HOME")
    base = Path(value).expanduser() if value else Path.home() / ".cache"
    return base / "ryopages"

NS = {
    "container": "urn:oasis:names:tc:opendocument:xmlns:container",
    "opf": "http://www.idpf.org/2007/opf",
    "dc": "http://purl.org/dc/elements/1.1/",
    "ncx": "http://www.daisy.org/z3986/2005/ncx/",
    "xhtml": "http://www.w3.org/1999/xhtml",
    "epub": "http://www.idpf.org/2007/ops",
}


class EpubError(Exception):
    pass


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _children(element, name):
    return [child for child in element if _local(child.tag) == name]


def _first(element, name):
    for child in element.iter():
        if _local(child.tag) == name:
            return child
    return None


class _TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1
        if tag in ("p", "div", "br", "li", "h1", "h2", "h3", "h4", "tr"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip and data.strip():
            self.parts.append(data.strip())


def html_to_text(markup: str) -> str:
    parser = _TextExtractor()
    try:
        parser.feed(markup)
    except Exception:
        return re.sub(r"<[^>]+>", " ", markup)
    text = " ".join(parser.parts)
    return re.sub(r"\s+", " ", text).strip()


class EpubBook:
    def __init__(self, path: Path):
        self.path = Path(path).expanduser()
        if not self.path.is_file():
            raise EpubError(f"No such file: {self.path}")
        try:
            self._zip = zipfile.ZipFile(self.path)
        except Exception as error:
            raise EpubError(f"Not a valid EPUB (zip): {error}") from error
        self.title = self.path.stem
        self.author = ""
        self.language = ""
        self.chapters = []  # [{id, href, path}] in spine order
        self.toc = []  # [{title, href, depth}] href relative to OPF dir
        self.cover_href = None
        self._opf_dir = ""
        self._parse()

    # -- parsing ------------------------------------------------------------

    def _read(self, name: str) -> bytes:
        return self._zip.read(name)

    def _parse(self):
        try:
            container = ET.fromstring(self._read("META-INF/container.xml"))
        except Exception as error:
            raise EpubError("Missing META-INF/container.xml") from error
        rootfile = _first(container, "rootfile")
        if rootfile is None or not rootfile.get("full-path"):
            raise EpubError("container.xml has no rootfile")
        opf_path = rootfile.get("full-path")
        self._opf_dir = posixpath.dirname(opf_path)
        try:
            opf = ET.fromstring(self._read(opf_path))
        except Exception as error:
            raise EpubError(f"Cannot parse OPF: {error}") from error

        metadata = _first(opf, "metadata")
        cover_id = None
        if metadata is not None:
            for child in metadata:
                name = _local(child.tag)
                text = (child.text or "").strip()
                if name == "title" and text:
                    self.title = text
                elif name == "creator" and text and not self.author:
                    self.author = text
                elif name == "language" and text and not self.language:
                    self.language = text
                elif name == "meta" and child.get("name") == "cover":
                    cover_id = child.get("content")

        manifest = {}
        manifest_el = _first(opf, "manifest")
        if manifest_el is not None:
            for item in _children(manifest_el, "item"):
                manifest[item.get("id")] = {
                    "href": unquote(item.get("href", "")),
                    "media_type": item.get("media-type", ""),
                    "properties": item.get("properties", ""),
                }

        spine_el = _first(opf, "spine")
        toc_id = spine_el.get("toc") if spine_el is not None else None
        if spine_el is not None:
            for ref in _children(spine_el, "itemref"):
                item = manifest.get(ref.get("idref"))
                if not item:
                    continue
                href = item["href"]
                self.chapters.append(
                    {
                        "id": ref.get("idref"),
                        "href": href,
                        "path": self._join(href),
                        "linear": ref.get("linear", "yes") != "no",
                    }
                )
        if not self.chapters:
            raise EpubError("EPUB spine is empty")

        for item_id, item in manifest.items():
            if "cover-image" in item["properties"] or item_id == cover_id:
                self.cover_href = item["href"]
                break

        nav_item = next(
            (i for i in manifest.values() if "nav" in i["properties"].split()),
            None,
        )
        if nav_item:
            self.toc = self._parse_nav(nav_item["href"])
        if not self.toc and toc_id and toc_id in manifest:
            self.toc = self._parse_ncx(manifest[toc_id]["href"])
        if not self.toc:
            self.toc = [
                {"title": f"Chapter {i + 1}", "href": c["href"], "depth": 0}
                for i, c in enumerate(self.chapters)
            ]

    def _join(self, href: str) -> str:
        href = unquote(urlparse(href).path)
        if self._opf_dir:
            return posixpath.normpath(posixpath.join(self._opf_dir, href))
        return posixpath.normpath(href)

    def _parse_nav(self, href: str):
        try:
            root = ET.fromstring(self._read(self._join(href)))
        except Exception:
            return []
        nav_dir = posixpath.dirname(href)
        toc_nav = None
        for element in root.iter():
            if _local(element.tag) == "nav":
                epub_type = element.get(f"{{{NS['epub']}}}type", "")
                if "toc" in epub_type or toc_nav is None:
                    toc_nav = element
                if "toc" in epub_type:
                    break
        if toc_nav is None:
            return []
        entries = []

        def walk(element, depth):
            for child in element:
                name = _local(child.tag)
                if name == "a" and child.get("href"):
                    target = unquote(child.get("href"))
                    if nav_dir and not target.startswith("/"):
                        target = posixpath.normpath(
                            posixpath.join(nav_dir, target)
                        )
                    title = "".join(child.itertext()).strip()
                    if title:
                        entries.append(
                            {"title": title, "href": target, "depth": depth}
                        )
                elif name in ("ol", "ul"):
                    walk(child, depth + (1 if depth or entries else 0))
                else:
                    walk(child, depth)

        walk(toc_nav, 0)
        return entries

    def _parse_ncx(self, href: str):
        try:
            root = ET.fromstring(self._read(self._join(href)))
        except Exception:
            return []
        ncx_dir = posixpath.dirname(href)
        entries = []

        def walk(element, depth):
            for child in _children(element, "navPoint"):
                label = _first(child, "text")
                content = _first(child, "content")
                title = (label.text or "").strip() if label is not None else ""
                target = content.get("src", "") if content is not None else ""
                if title and target:
                    target = unquote(target)
                    if ncx_dir and not target.startswith("/"):
                        target = posixpath.normpath(
                            posixpath.join(ncx_dir, target)
                        )
                    entries.append(
                        {"title": title, "href": target, "depth": depth}
                    )
                walk(child, depth + 1)

        nav_map = _first(root, "navMap")
        if nav_map is not None:
            walk(nav_map, 0)
        return entries

    # -- content --------------------------------------------------------------

    def chapter_index_for_href(self, href: str):
        target = posixpath.normpath(unquote(urlparse(href).path))
        for index, chapter in enumerate(self.chapters):
            if posixpath.normpath(chapter["href"]) == target:
                return index
        return None

    def cover_bytes(self):
        if not self.cover_href:
            return None
        try:
            return self._read(self._join(self.cover_href))
        except Exception:
            return None

    def chapter_text(self, index: int) -> str:
        try:
            markup = self._read(self.chapters[index]["path"]).decode(
                "utf-8", errors="replace"
            )
        except Exception:
            return ""
        return html_to_text(markup)

    def extract(self) -> Path:
        """Extract to a cache dir keyed by content hash; return its path."""
        digest = hashlib.sha256()
        with open(self.path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 256), b""):
                digest.update(chunk)
        target = cache_dir() / "epub" / digest.hexdigest()[:24]
        marker = target / ".complete"
        if marker.is_file():
            return target
        target.mkdir(parents=True, exist_ok=True)
        root = target.resolve()
        for info in self._zip.infolist():
            name = info.filename
            if name.endswith("/"):
                continue
            destination = (target / name).resolve()
            if root not in destination.parents and destination != root:
                continue  # zip-slip guard
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(self._zip.read(info))
        marker.write_text("ok", encoding="utf-8")
        return target

    def chapter_file(self, extract_dir: Path, index: int) -> Path:
        return extract_dir / self.chapters[index]["path"]
