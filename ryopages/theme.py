"""Live Ryoku palette rendering for Ryopages.

The shell writes its matugen palette to ~/.cache/ryoku/colors.json.  Ryopages
watches that file and reloads its CSS whenever the wallpaper scheme changes,
matching the behaviour of Ryonotes and the other Ryoku-native apps.
"""

import json
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk

COLORS_JSON = Path.home() / ".cache" / "ryoku" / "colors.json"

FALLBACK = {
    "background": "#080c0d",
    "surface": "#080c0d",
    "surfaceContainerLowest": "#040607",
    "surfaceContainerLow": "#111516",
    "surfaceContainer": "#15191a",
    "surfaceContainerHigh": "#1f2425",
    "surfaceContainerHighest": "#2a2f30",
    "onSurface": "#dde2e4",
    "onSurfaceVariant": "#bdc6c8",
    "primary": "#80d0df",
    "onPrimary": "#002c33",
    "primaryContainer": "#00454f",
    "onPrimaryContainer": "#9eedfd",
    "outline": "#858e90",
    "outlineVariant": "#394244",
    "error": "#fcb2a9",
}


def load_palette() -> dict:
    """Return the live palette, falling back to a dark Ryoku-like scheme."""
    try:
        data = json.loads(COLORS_JSON.read_text(encoding="utf-8"))
        return {**FALLBACK, **{k: v for k, v in data.items() if isinstance(v, str)}}
    except Exception:
        return dict(FALLBACK)


def css_for(p: dict) -> bytes:
    return f"""
    .rp-window {{
        background: {p['background']};
        color: {p['onSurface']};
        font-family: Geologica, sans-serif;
    }}
    .rp-topbar {{
        background: {p['background']};
        padding: 10px 14px;
        border-bottom: 1px solid {p['outlineVariant']};
    }}
    .rp-logo {{
        font-family: monospace;
        font-weight: 700;
        letter-spacing: 3px;
    }}
    .rp-logo-mark {{ color: {p['primary']}; font-weight: 700; }}
    .rp-path {{
        background: {p['surfaceContainer']};
        color: {p['onSurfaceVariant']};
        border: 1px solid {p['outlineVariant']};
        border-radius: 6px;
        padding: 6px 14px;
        font-family: monospace;
        font-size: 10pt;
    }}
    .rp-path:hover {{
        border-color: {p['primary']};
        color: {p['onSurface']};
    }}
    .rp-sidebar {{
        background: {p['background']};
        border-right: 1px solid {p['outlineVariant']};
        padding: 12px 12px 16px 12px;
    }}
    .rp-section {{
        font-family: monospace;
        font-size: 9pt;
        letter-spacing: 2px;
        color: {p['onSurface']};
        margin-top: 18px;
        margin-bottom: 8px;
    }}
    .rp-section-num {{ color: {p['onSurfaceVariant']}; font-size: 8pt; }}
    .rp-section-kanji {{ color: {p['onSurfaceVariant']}; }}
    .rp-rule {{ background: {p['outlineVariant']}; min-height: 1px; }}
    .rp-doc-title {{ font-size: 13pt; font-weight: 700; color: {p['onSurface']}; }}
    .rp-meta-label {{
        font-family: monospace;
        font-size: 8pt;
        letter-spacing: 1px;
        color: {p['outline']};
        margin-top: 8px;
    }}
    .rp-meta-value {{ font-size: 10pt; color: {p['onSurfaceVariant']}; }}
    .rp-mono {{ font-family: monospace; }}
    .rp-control-row {{ margin-top: 4px; margin-bottom: 4px; }}
    .rp-button {{
        background: {p['surfaceContainer']};
        color: {p['onSurface']};
        border: 1px solid {p['outlineVariant']};
        border-radius: 6px;
        padding: 7px 10px;
        font-family: monospace;
        font-size: 9pt;
        letter-spacing: 1px;
        box-shadow: none;
    }}
    .rp-button:hover {{
        background: {p['surfaceContainerHigh']};
        border-color: {p['primary']};
    }}
    .rp-button:checked {{
        background: {p['surfaceContainerHighest']};
        color: {p['primary']};
        border-color: {p['primary']};
    }}
    .rp-entry {{
        background: {p['surfaceContainerLow']};
        color: {p['onSurface']};
        border: 1px solid {p['outlineVariant']};
        border-radius: 6px;
        padding: 6px 8px;
        font-family: monospace;
    }}
    .rp-entry:focus {{ border-color: {p['primary']}; }}
    .rp-zoom-label {{
        font-family: monospace;
        font-size: 10pt;
        color: {p['onSurface']};
    }}
    .rp-hint {{ font-size: 9pt; color: {p['outline']}; margin-top: 8px; }}
    .rp-viewer {{ background: {p['surfaceContainerLowest']}; }}
    .rp-canvas {{ background: {p['surfaceContainerLowest']}; }}
    .rp-empty-mark {{ font-size: 54pt; font-weight: 700; color: {p['primary']}; }}
    .rp-empty-title {{
        font-family: monospace;
        font-size: 30pt;
        font-weight: 700;
        letter-spacing: 8px;
        color: {p['onSurface']};
    }}
    .rp-empty-sub {{ font-size: 12pt; color: {p['onSurfaceVariant']}; }}
    .rp-empty-hint {{
        font-family: monospace;
        font-size: 9pt;
        letter-spacing: 1px;
        color: {p['outline']};
    }}
    .rp-footer {{
        border-top: 1px solid {p['outlineVariant']};
        padding: 6px 14px;
        font-family: monospace;
        font-size: 8.5pt;
        color: {p['onSurfaceVariant']};
        background: {p['background']};
    }}
    .rp-accent {{ color: {p['primary']}; }}
    .rp-outline-scroll {{
        background: {p['surfaceContainerLow']};
        border: 1px solid {p['outlineVariant']};
        border-radius: 6px;
        padding: 4px;
    }}
    .rp-outline-row {{ border-radius: 4px; padding: 1px 2px; }}
    .rp-outline-row:hover {{ background: {p['surfaceContainer']}; }}
    .rp-outline-active {{ background: {p['primaryContainer']}; }}
    .rp-outline-active label {{ color: {p['onPrimaryContainer']}; }}
    .rp-outline-button {{
        background: transparent;
        border: none;
        box-shadow: none;
        padding: 5px 6px;
        color: {p['onSurfaceVariant']};
        font-size: 10pt;
    }}
    .rp-outline-toggle {{
        color: {p['outline']};
        font-family: monospace;
        font-size: 10pt;
        padding: 2px;
        min-width: 16px;
    }}
    .rp-outline-page {{
        font-family: monospace;
        font-size: 8pt;
        color: {p['outline']};
    }}
    .rp-thumbnail-scroll {{
        background: {p['surfaceContainerLow']};
        border: 1px solid {p['outlineVariant']};
        border-radius: 6px;
        padding: 6px;
    }}
    .rp-thumbnail-button {{
        background: transparent;
        border: none;
        box-shadow: none;
        padding: 4px;
        border-radius: 6px;
    }}
    .rp-thumbnail-button:hover {{ background: {p['surfaceContainer']}; }}
    .rp-thumbnail-card {{
        background: {p['surface']};
        border: 1px solid {p['outlineVariant']};
        border-radius: 5px;
        padding: 5px;
    }}
    .rp-thumbnail-active .rp-thumbnail-card {{
        border: 2px solid {p['primary']};
        background: {p['primaryContainer']};
    }}
    .rp-thumbnail-placeholder {{
        font-size: 28pt;
        font-weight: 700;
        color: {p['primary']};
        background: {p['surfaceContainer']};
        border-radius: 4px;
    }}
    .rp-thumbnail-page {{
        font-family: monospace;
        font-size: 8.5pt;
        color: {p['onSurfaceVariant']};
    }}
    .rp-highlight-chip {{ font-size: 13pt; }}
    .rp-highlight-important {{ color: #f6c453; }}
    .rp-highlight-understood {{ color: #7ee2a0; }}
    .rp-highlight-doubt {{ color: #ff9a9a; }}
    .rp-highlight-quote {{ font-size: 9pt; color: {p['onSurface']}; }}
    .rp-highlight-active {{
        background: {p['primaryContainer']};
        border: 1px solid {p['primary']};
    }}
    .rp-color-button {{ font-size: 8pt; padding: 6px 4px; }}
    .rp-color-button:checked {{
        background: {p['primary']};
        color: {p['onPrimary']};
    }}
    .rp-search {{
        background: {p['surfaceContainerLow']};
        border: 1px solid {p['outlineVariant']};
        border-radius: 6px;
        color: {p['onSurface']};
        font-family: monospace;
    }}
    .rp-search:focus {{ border-color: {p['primary']}; }}
    .rp-search-result {{
        font-family: monospace;
        font-size: 9pt;
        color: {p['onSurfaceVariant']};
    }}
    .rp-recent-row {{
        background: transparent;
        border: none;
        box-shadow: none;
        border-radius: 4px;
        padding: 6px 8px;
        color: {p['onSurfaceVariant']};
        font-size: 10pt;
    }}
    .rp-recent-row:hover {{
        background: {p['surfaceContainerLow']};
        color: {p['onSurface']};
    }}
    .rp-recent-page {{
        font-family: monospace;
        font-size: 8pt;
        color: {p['outline']};
    }}
    .rp-shelf {{ padding: 28px 32px 36px 32px; }}
    .rp-shelf-title {{
        font-family: monospace;
        font-size: 28pt;
        font-weight: 700;
        letter-spacing: 6px;
        color: {p['onSurface']};
    }}
    .rp-card {{
        background: {p['surfaceContainerLow']};
        border: 1px solid {p['outlineVariant']};
        border-radius: 8px;
        padding: 12px;
    }}
    .rp-card:hover {{ border-color: {p['primary']}; }}
    .rp-card-missing {{ opacity: 0.55; }}
    .rp-card-main {{
        background: transparent;
        border: none;
        box-shadow: none;
        padding: 0;
        color: {p['onSurface']};
    }}
    .rp-card-placeholder {{
        font-size: 54pt;
        font-weight: 700;
        color: {p['primary']};
        background: {p['surfaceContainer']};
        border-radius: 6px;
    }}
    .rp-card-title {{ font-size: 11pt; font-weight: 700; color: {p['onSurface']}; }}
    .rp-card-meta {{ font-size: 9pt; color: {p['onSurfaceVariant']}; }}
    .rp-card-progress {{
        font-family: monospace;
        font-size: 8.5pt;
        color: {p['primary']};
    }}
    .rp-card-remove {{ color: {p['outline']}; padding: 2px; }}
    .rp-card-remove:hover {{ color: {p['error']}; }}
    scrollbar trough {{ background: {p['surfaceContainerLow']}; }}
    scrollbar slider {{
        background: {p['outlineVariant']};
        border-radius: 6px;
        min-width: 8px;
        min-height: 8px;
    }}
    scrollbar slider:hover {{ background: {p['primary']}; }}
    """.encode()


class ThemeWatcher:
    """Reload application CSS whenever Ryoku's colors.json changes."""

    def __init__(self, on_reload=None):
        self.on_reload = on_reload
        self.palette = load_palette()
        self.provider = Gtk.CssProvider()
        display = Gdk.Display.get_default()
        if display is not None:
            Gtk.StyleContext.add_provider_for_display(
                display,
                self.provider,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
            )
        self.reload()
        self._monitor = None
        if COLORS_JSON.parent.exists():
            palette_file = Gio.File.new_for_path(str(COLORS_JSON))
            self._monitor = palette_file.monitor_file(Gio.FileMonitorFlags.NONE, None)
            self._monitor.connect("changed", self._on_changed)

    def reload(self):
        self.palette = load_palette()
        self.provider.load_from_data(css_for(self.palette))
        if self.on_reload:
            self.on_reload()

    def _on_changed(self, *_args):
        GLib.timeout_add(150, lambda: (self.reload(), False)[1])
