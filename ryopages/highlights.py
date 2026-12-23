"""Sidecar highlight store and Ryonotes export for Ryopages.

Highlights live in Ryopages' own data directory, never inside the PDF,
so originals stay pristine and read-only files can still be highlighted.
Documents are keyed by a content hash, so a moved or renamed PDF
reattaches to its highlights.
"""

import hashlib
import json
import os
import re
import time
import uuid
from pathlib import Path

from .library import data_dir

HIGHLIGHTS_PATH = data_dir() / "highlights.json"

# Fixed colours with meaning, readable on white pages.
HIGHLIGHT_COLORS = {
    "important": "#f6c453",
    "understood": "#7ee2a0",
    "doubt": "#ff9a9a",
}
DEFAULT_COLOR = "important"


def document_key(path: Path) -> str:
    """Content hash identity for a PDF (survives moves/renames)."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 256), b""):
            digest.update(chunk)
    return digest.hexdigest()


class HighlightStore:
    def __init__(self, path: Path = HIGHLIGHTS_PATH):
        self.path = path
        self.documents = {}
        self.highlights = []
        self.load()

    def load(self):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.documents = data.get("documents", {}) or {}
            self.highlights = data.get("highlights", []) or []
        except Exception:
            self.documents = {}
            self.highlights = []

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(".json.tmp")
        tmp_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "documents": self.documents,
                    "highlights": self.highlights,
                },
                indent=2,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        tmp_path.replace(self.path)

    def register_document(self, doc_key: str, path: Path, title: str):
        self.documents[doc_key] = {
            "path": str(path),
            "title": title,
            "updated": time.time(),
        }
        self.save()

    def for_document(self, doc_key: str):
        items = [h for h in self.highlights if h.get("doc_key") == doc_key]
        return sorted(
            items,
            key=lambda h: (h.get("page", 0), h.get("created", 0)),
        )

    def add(self, doc_key, page, page_rects, text, color=DEFAULT_COLOR, anchor=None):
        now = time.time()
        record = {
            "id": uuid.uuid4().hex,
            "doc_key": doc_key,
            "page": int(page),
            "page_rects": page_rects,
            "text": text,
            "color": color if color in HIGHLIGHT_COLORS else DEFAULT_COLOR,
            "note": "",
            "anchor": anchor,
            "created": now,
            "modified": now,
        }
        self.highlights.append(record)
        self.save()
        return record

    def get(self, highlight_id):
        for record in self.highlights:
            if record.get("id") == highlight_id:
                return record
        return None

    def update(self, highlight_id, **fields):
        record = self.get(highlight_id)
        if record is None:
            return None
        for key in ("note", "color"):
            if key in fields:
                record[key] = fields[key]
        record["modified"] = time.time()
        self.save()
        return record

    def delete(self, highlight_id):
        before = len(self.highlights)
        self.highlights = [
            h for h in self.highlights if h.get("id") != highlight_id
        ]
        if len(self.highlights) != before:
            self.save()
            return True
        return False


def ryonotes_vault() -> Path:
    """Best-effort Ryonotes vault location (default ~/Notes)."""
    config_dir = Path(
        os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")
    ).expanduser() / "ryonotes"
    for name in ("ui-state.json", "config.json"):
        try:
            data = json.loads((config_dir / name).read_text(encoding="utf-8"))
        except Exception:
            continue
        for key in ("vault", "vault_path", "vaultPath", "notes_dir"):
            value = data.get(key)
            if isinstance(value, str) and value:
                return Path(value).expanduser()
    return Path.home() / "Notes"


def _safe_filename(title: str) -> str:
    cleaned = re.sub(r"[\\/:*?\"<>|]+", " ", title).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return (cleaned or "Untitled PDF")[:90]


def _highlight_block(record) -> str:
    lines = [f"<!-- ryopages-highlight:{record['id']} -->"]
    for line in (record.get("text") or "").strip().splitlines() or [""]:
        lines.append(f"> {line}" if line else ">")
    if (record.get("anchor") or {}).get("type") == "epub":
        lines.append(f"> — ch. {int(record.get('page', 0)) + 1}")
    else:
        lines.append(f"> — p. {int(record.get('page', 0)) + 1}")
    note = (record.get("note") or "").strip()
    if note:
        lines.append("")
        lines.append(note)
    return "\n".join(lines)


def export_to_ryonotes(store: HighlightStore, doc_key: str, title: str,
                       source_path: Path, include_ids=None) -> Path:
    """Write/update the document's highlights note in the Ryonotes vault.

    A managed block between markers is regenerated from the union of
    highlights already exported and the ones requested, so re-exporting
    never duplicates quotes and user text outside the block survives.
    """
    vault = ryonotes_vault()
    folder = vault / "Ryopages"
    folder.mkdir(parents=True, exist_ok=True)
    note_path = folder / f"{_safe_filename(title)} highlights.md"

    all_records = store.for_document(doc_key)
    by_id = {r["id"]: r for r in all_records}
    if include_ids is None:
        wanted = set(by_id)
    else:
        wanted = {i for i in include_ids if i in by_id}

    existing = ""
    if note_path.is_file():
        existing = note_path.read_text(encoding="utf-8")
        wanted.update(re.findall(r"ryopages-highlight:([0-9a-f]+)", existing))
        wanted &= set(by_id)

    records = [r for r in all_records if r["id"] in wanted]
    start_marker = f"<!-- ryopages:begin {doc_key} -->"
    end_marker = f"<!-- ryopages:end {doc_key} -->"
    managed_lines = [
        start_marker,
        f"Source: `{source_path}`",
        "",
    ]
    for record in records:
        managed_lines.append(_highlight_block(record))
        managed_lines.append("")
    managed_lines.append(end_marker)
    managed = "\n".join(managed_lines)

    if start_marker in existing and end_marker in existing:
        pattern = re.compile(
            re.escape(start_marker) + r".*?" + re.escape(end_marker),
            re.DOTALL,
        )
        content = pattern.sub(managed, existing, count=1)
    elif existing.strip():
        content = existing.rstrip() + "\n\n" + managed + "\n"
    else:
        content = f"# {title} — highlights\n\n{managed}\n"

    tmp_path = note_path.with_suffix(".md.tmp")
    tmp_path.write_text(content, encoding="utf-8")
    tmp_path.replace(note_path)
    return note_path
