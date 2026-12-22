# Ryopages

A PDF reader native to the Ryoku desktop — lithic/Ryofiles-shaped, wearing
Ryoku's live matugen palette, built with Python + GTK4/libadwaita + Poppler.

Ryoku had no native PDF reader; PDFs opened in Chrome. Ryopages is the missing
sibling, designed for reports, notes and question papers that can live
anywhere on disk. There is no forced library folder.

## Phase 0

- Open a PDF from anywhere: file picker (`Ctrl+O`), drag and drop, the
  `ryopages file.pdf` command, or the desktop entry's PDF handler.
- Native Poppler rendering with page shadow/border on the Ryoku surface.
- Page navigation: sidebar controls, page-number entry, arrow keys,
  Page Up/Down, Space, Home/End.
- Zoom: fit width, fit page, actual size, `Ctrl++` / `Ctrl+-` / `Ctrl+0`,
  and Ctrl+scroll.
- Live recolouring from `~/.cache/ryoku/colors.json` when the wallpaper
  scheme changes.
- Remembered window size, sidebar visibility and zoom mode.

PDF-only for v1. EPUB is a later phase, not a v1 promise.

## Run

```sh
cd ~/Projects/ryopages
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

- **Phase 1:** recents/library shelf, resume-where-you-left-off, text search,
  outline/bookmarks sidebar, continuous scroll.
- **Phase 2:** highlights/annotations and the Ryonotes tie-in.
- **Phase 3:** EPUB support.
- **Later:** optional local NPU features such as semantic library search.
