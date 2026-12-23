# Ryopages plan

## Decisions

- Name: **Ryopages** (chosen 2026-12-23, replacing the working name RyoRead).
- Scope: **PDF-only v1**; EPUB later.
- PDFs can live anywhere. Design around open-from-anywhere plus a
  recents/library index, not a fixed library folder.
- Stack: Python + GTK4/libadwaita + Poppler, lithic/Ryofiles shape language,
  live matugen palette from `~/.cache/ryoku/colors.json`, Geologica font.
- Commit every change; push only at Balraj's go-ahead.

## Phases

### Phase 0 — scaffold and rendering proof

- [x] Project scaffold, README and plan
- [x] Lithic window with live palette watcher
- [x] Open PDF via picker, drag/drop, CLI and desktop handler
- [x] Poppler page rendering
- [x] Page navigation and zoom controls
- [x] Desktop entry, icon and `ryopages` command

### Phase 1 — recents, resume and search

- [x] Recents/library shelf with thumbnails
- [x] Resume page, zoom and scroll position per document
- [x] Text search with highlighted matches

### Phase 1.5 — outline and continuous scroll

- [x] PDF outline/bookmarks sidebar
- [x] Continuous scroll with virtualized page rendering

### Phase 1.6 — thumbnails and text selection

- [x] Page thumbnails
- [x] Text selection and copy

### Phase 2 — highlights and Ryonotes tie-in

- [x] Sidecar highlights with notes, keyed by content hash
- [x] Send highlighted text / notes into Ryonotes
- [ ] Bookmarks and reading progress (later)

### Phase 3 — EPUB (WebKitGTK)

- [x] EPUB parser (spine/TOC/cover), WebKit reader, font-size controls
- [x] Shared recents/resume model with PDFs
- [x] EPUB search and highlights parity (3.2)

### Later

- Optional NPU semantic search over the library
- Packaging for Ryostore/AUR once the app settles
