# Ryopages

A PDF reader native to the Ryoku desktop — lithic/Ryofiles-shaped, wearing
Ryoku's live matugen palette, built with Python + GTK4/libadwaita + Poppler.

Ryoku had no native PDF reader; PDFs opened in Chrome. Ryopages is the missing
sibling, designed for reports, notes and question papers that can live
anywhere on disk. There is no forced library folder.

## Features

- Open a PDF from anywhere: file picker (`Ctrl+O`), drag and drop, the
  `ryopages file.pdf` command, or the desktop entry's PDF handler.
- Native Poppler rendering with page shadow/border on the Ryoku surface.
- Library shelf with recent documents, first-page thumbnails, progress and
  remove-from-recents.
- Resume where you left off per document: page, zoom mode/level and scroll
  position are remembered in a local library index.
- Full-text search (`Ctrl+F`) with highlighted matches, match count,
  Enter/F3 for next and Shift+Enter/Shift+F3 for previous.
- Continuous scroll through the whole document with virtualized rendering
  (only visible pages are drawn), page-number labels in the gaps, and the
  current page tracked as you scroll.
- PDF outline/bookmarks sidebar with expand/collapse, page numbers,
  click-to-jump and active-section highlighting.
- Sidebar page thumbnails, generated lazily and cached, with click-to-jump
  and active-page highlighting that follows scrolling.
- Text selection: drag across pages to select, double-click a word,
  triple-click a line, `Ctrl+A` selects the current page, `Ctrl+C` copies.
- EPUB reading via WebKitGTK: spine/TOC, cover, chapter resume,
  adjustable font size, live matugen theme. Requires `webkitgtk-6.0`.
- Highlights with notes (`Ctrl+H`), stored in a sidecar file keyed by
  content hash so PDFs stay pristine and moved files keep their
  highlights. Export highlights to the Ryonotes vault as markdown.
- Page navigation: sidebar controls, page-number entry, arrow keys,
  Page Up/Down, Space, Home/End.
- Zoom: fit width, fit page, actual size, `Ctrl++` / `Ctrl+-` / `Ctrl+0`,
  and Ctrl+scroll.
- Live recolouring from `~/.cache/ryoku/colors.json` when the wallpaper
  scheme changes.
- Remembered window size and sidebar visibility.

PDF-only for v1. EPUB is a later phase, not a v1 promise.

## Run

```sh
cd ~/hermoine-space/projects/ryopages
python3 -m ryopages
python3 -m ryopages ~/Downloads/report.pdf
```

## Install locally

```sh
install -Dm755 data/ryopages ~/.local/bin/ryopages
install -Dm644 data/dev.ryoku.ryopages.desktop \
  ~/.local/share/applications/dev.ryoku.ryopages.desktop
install -Dm644 data/dev.ryoku.ryopages.svg \
  ~/.local/share/icons/hicolor/scalable/apps/dev.ryoku.ryopages.svg
```

## Roadmap

- **Next:** packaging (Ryostore/AUR), bookmarks.
- **Phase 2:** highlights/annotations and the Ryonotes tie-in.
- **Phase 3:** EPUB support.
- **Later:** optional local NPU features such as semantic library search.
