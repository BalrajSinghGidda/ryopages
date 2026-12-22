"""Recents/library index and per-document reading state for Ryopages.

PDFs can live anywhere, so Ryopages keeps a small JSON index of documents it
has opened instead of forcing a library folder.  Each record remembers where
the reader left off: page, zoom mode/level and scroll position.
"""

import hashlib
import json
import os
import time
from pathlib import Path

import cairo
import gi

gi.require_version("Poppler", "0.18")
from gi.repository import Gio, Poppler

MAX_RECENTS = 48
THUMBNAIL_WIDTH = 240


def _xdg_dir(env_name: str, fallback: Path) -> Path:
    value = os.environ.get(env_name)
    return Path(value).expanduser() if value else fallback


def data_dir() -> Path:
    return _xdg_dir("XDG_DATA_HOME", Path.home() / ".local" / "share") / "ryopages"


def cache_dir() -> Path:
    return _xdg_dir("XDG_CACHE_HOME", Path.home() / ".cache") / "ryopages"


LIBRARY_PATH = data_dir() / "library.json"
THUMBNAIL_DIR = cache_dir() / "thumbnails"
PAGE_THUMBNAIL_DIR = cache_dir() / "page-thumbnails"
PAGE_THUMBNAIL_WIDTH = 160


def _now() -> float:
    return time.time()


def _record_key(path: Path) -> str:
    try:
        return str(path.expanduser().resolve())
    except Exception:
        return str(path.expanduser().absolute())


class LibraryStore:
    """JSON-backed store of recently opened PDFs and reading positions."""

    def __init__(self, path: Path = LIBRARY_PATH):
        self.path = path
        self.records = {}
        self.load()

    def load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            records = data.get("documents", {}) if isinstance(data, dict) else {}
            if isinstance(records, dict):
                self.records = {
                    str(key): value
                    for key, value in records.items()
                    if isinstance(value, dict) and value.get("path")
                }
        except Exception:
            self.records = {}

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.path.with_suffix(".json.tmp")
            payload = {"version": 1, "documents": self.records}
            tmp_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
            tmp_path.replace(self.path)
        except Exception:
            # The library is a convenience index; never break reading for it.
            pass

    def get(self, path: Path):
        return self.records.get(_record_key(path))

    def recents(self, limit: int = MAX_RECENTS):
        records = sorted(
            self.records.values(),
            key=lambda record: float(record.get("last_opened", 0)),
            reverse=True,
        )
        return records[:limit]

    def remove(self, path_value: str) -> None:
        key = _record_key(Path(path_value))
        if key in self.records:
            del self.records[key]
            self.save()

    def touch_opened(self, path: Path, title: str, page_count: int) -> dict:
        """Create/update a record when a document is opened; return it."""
        key = _record_key(path)
        record = dict(self.records.get(key, {}))
        try:
            stat = path.stat()
            size = stat.st_size
            mtime_ns = stat.st_mtime_ns
        except Exception:
            size = int(record.get("size", 0) or 0)
            mtime_ns = int(record.get("mtime_ns", 0) or 0)
        record.update(
            {
                "path": key,
                "title": title or path.stem,
                "filename": path.name,
                "page_count": int(page_count),
                "size": int(size),
                "mtime_ns": int(mtime_ns),
                "last_opened": _now(),
            }
        )
        record.setdefault("last_page", 0)
        record.setdefault("zoom_mode", "fit-width")
        record.setdefault("zoom", 1.0)
        record.setdefault("scroll_x", 0.0)
        record.setdefault("scroll_y", 0.0)
        self.records[key] = record
        self._prune()
        self.save()
        return record

    def update_position(
        self,
        path: Path,
        *,
        page: int,
        page_count: int,
        zoom_mode: str,
        zoom: float,
        scroll_x: float,
        scroll_y: float,
    ) -> None:
        key = _record_key(path)
        record = self.records.get(key)
        if record is None:
            return
        record.update(
            {
                "last_page": int(page),
                "page_count": int(page_count),
                "zoom_mode": zoom_mode,
                "zoom": float(zoom),
                "scroll_x": float(scroll_x),
                "scroll_y": float(scroll_y),
                "scroll_mode": "continuous",
                "last_read": _now(),
            }
        )
        self.save()

    def _prune(self) -> None:
        if len(self.records) <= MAX_RECENTS:
            return
        keep = self.recents(MAX_RECENTS)
        self.records = {_record_key(Path(record["path"])): record for record in keep}


def thumbnail_path_for(record: dict) -> Path:
    identity = "|".join(
        [
            str(record.get("path", "")),
            str(record.get("size", "")),
            str(record.get("mtime_ns", "")),
        ]
    )
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]
    return THUMBNAIL_DIR / f"{digest}.png"


def ensure_thumbnail(record: dict):
    """Render/cache a first-page thumbnail; return its Path or None."""
    source = Path(str(record.get("path", ""))).expanduser()
    if not source.is_file():
        return None
    thumbnail = thumbnail_path_for(record)
    if thumbnail.is_file() and thumbnail.stat().st_size > 0:
        return thumbnail
    try:
        document = Poppler.Document.new_from_gfile(
            Gio.File.new_for_path(str(source)), None, None
        )
        if document.get_n_pages() <= 0:
            return None
        page = document.get_page(0)
        page_width, page_height = page.get_size()
        if page_width <= 0 or page_height <= 0:
            return None
        scale = THUMBNAIL_WIDTH / page_width
        width = max(1, int(round(page_width * scale)))
        height = max(1, int(round(page_height * scale)))
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, height)
        context = cairo.Context(surface)
        context.set_source_rgb(1, 1, 1)
        context.paint()
        context.scale(scale, scale)
        page.render(context)
        THUMBNAIL_DIR.mkdir(parents=True, exist_ok=True)
        tmp_path = thumbnail.with_suffix(".png.tmp")
        surface.write_to_png(str(tmp_path))
        tmp_path.replace(thumbnail)
        return thumbnail
    except Exception:
        return None


def _document_cache_key(path: Path) -> str:
    try:
        stat = path.stat()
        identity = f"{path.expanduser().resolve()}|{stat.st_size}|{stat.st_mtime_ns}"
    except Exception:
        identity = str(path.expanduser())
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]


def page_thumbnail_path(path: Path, page_index: int) -> Path:
    return (
        PAGE_THUMBNAIL_DIR
        / _document_cache_key(path)
        / f"page-{page_index + 1:04d}.png"
    )


def ensure_page_thumbnail(path: Path, page_index: int):
    """Render/cache one page thumbnail; return its Path or None."""
    source = Path(path).expanduser()
    if not source.is_file() or page_index < 0:
        return None
    thumbnail = page_thumbnail_path(source, page_index)
    if thumbnail.is_file() and thumbnail.stat().st_size > 0:
        return thumbnail
    try:
        document = Poppler.Document.new_from_gfile(
            Gio.File.new_for_path(str(source)), None, None
        )
        if page_index >= document.get_n_pages():
            return None
        page = document.get_page(page_index)
        page_width, page_height = page.get_size()
        if page_width <= 0 or page_height <= 0:
            return None
        scale = PAGE_THUMBNAIL_WIDTH / page_width
        width = max(1, int(round(page_width * scale)))
        height = max(1, int(round(page_height * scale)))
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, height)
        context = cairo.Context(surface)
        context.set_source_rgb(1, 1, 1)
        context.paint()
        context.scale(scale, scale)
        page.render(context)
        thumbnail.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = thumbnail.with_suffix(".png.tmp")
        surface.write_to_png(str(tmp_path))
        tmp_path.replace(thumbnail)
        return thumbnail
    except Exception:
        return None
