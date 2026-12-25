"""Ryopages: a lithic, Ryoku-native PDF reader.

Phase 0 proved native Poppler rendering.  Phase 1 added the daily-reader
layer: a recents/library shelf for PDFs that live anywhere, per-document
resume (page, zoom and scroll), and full-text search with highlighted
matches.  Phase 1.5 adds continuous scroll with virtualized page rendering
and a PDF outline/bookmarks sidebar.  Phase 1.6 adds sidebar page
thumbnails and drag text selection with copy.  Phase 2 adds sidecar
highlights with notes and Ryonotes vault export.
"""

import bisect
import json
import math
import sys
import time
from collections import OrderedDict
from pathlib import Path
from urllib.parse import urlparse

import cairo
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("Poppler", "0.18")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Adw, Gdk, GdkPixbuf, Gio, GLib, Gtk, Pango, Poppler

from .epub import EpubBook
from .highlights import (
    DEFAULT_COLOR,
    HIGHLIGHT_COLORS,
    HighlightStore,
    document_key,
    export_to_ryonotes,
)
from .library import LibraryStore, ensure_page_thumbnail, ensure_thumbnail
from .state import load_state, save_state
from .theme import ThemeWatcher

APP_ID = "dev.ryoku.ryopages"
APP_NAME = "Ryopages"
PAGE_PADDING = 64
PAGE_GAP = 28
MIN_ZOOM = 0.25
MAX_ZOOM = 4.0
MAX_SEARCH_MATCHES = 1000


def _clamp(value, low, high):
    return max(low, min(high, value))


def _format_size(size: int) -> str:
    units = ["B", "KiB", "MiB", "GiB"]
    value = float(size)
    for unit in units:
        if value < 1024 or unit == units[-1]:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"


def _display_path(path: Path) -> str:
    try:
        return "~/" + str(path.relative_to(Path.home()))
    except ValueError:
        return str(path)


def _relative_time(timestamp) -> str:
    try:
        delta = max(0, time.time() - float(timestamp))
    except Exception:
        return ""
    if delta < 60:
        return "just now"
    if delta < 3600:
        return f"{int(delta // 60)}m ago"
    if delta < 86400:
        return f"{int(delta // 3600)}h ago"
    if delta < 86400 * 30:
        return f"{int(delta // 86400)}d ago"
    return time.strftime("%d %b %Y", time.localtime(float(timestamp)))


def _hex_rgba(value: str, alpha: float = 1.0):
    colour = Gdk.RGBA()
    if not colour.parse(value):
        colour.parse("#888888")
    colour.alpha = alpha
    return colour


def _rounded_rect(cr, x, y, width, height, radius):
    radius = min(radius, width / 2, height / 2)
    cr.new_path()
    cr.arc(x + width - radius, y + radius, radius, -math.pi / 2, 0)
    cr.arc(x + width - radius, y + height - radius, radius, 0, math.pi / 2)
    cr.arc(x + radius, y + height - radius, radius, math.pi / 2, math.pi)
    cr.arc(x + radius, y + radius, radius, math.pi, 3 * math.pi / 2)
    cr.close_path()


class RyopagesWindow(Adw.ApplicationWindow):
    def __init__(self, app):
        self._state = load_state()
        width = int(self._state.get("window_width", 1280))
        height = int(self._state.get("window_height", 820))
        super().__init__(
            application=app,
            title=APP_NAME,
            default_width=_clamp(width, 900, 2400),
            default_height=_clamp(height, 600, 1600),
        )
        self.add_css_class("rp-window")

        self.library = LibraryStore()
        self.document = None
        self.file_path = None
        self.document_title = ""
        self.page_index = 0
        self.zoom_mode = self._state.get("zoom_mode", "fit-width")
        if self.zoom_mode not in {"fit-width", "fit-page", "manual"}:
            self.zoom_mode = "fit-width"
        self.zoom = _clamp(float(self._state.get("zoom", 1.0)), MIN_ZOOM, MAX_ZOOM)
        self.effective_zoom = self.zoom
        self._last_canvas_width = 0
        self._updating_controls = False
        self._restoring = False
        self._save_timer = None
        self._search_timer = None
        self._pending_scroll = None
        self._pending_scroll_attempts = 0
        self._pending_scroll_is_continuous = True
        self.page_sizes = []
        self.page_offsets = []
        self.page_rendered_heights = []
        self.document_height = 0
        self.outline_entries = []
        self.outline_rows = {}
        self.outline_collapsed = set()
        self.active_outline_id = None
        self._page_surface_cache = OrderedDict()
        self._page_surface_scale = None
        self.thumbnail_rows = {}
        self.thumbnail_pictures = {}
        self._thumbnail_generation = 0
        self._thumbnail_queue = []
        self.selection_start = None
        self.selection_end = None
        self.selection_style = Poppler.SelectionStyle.GLYPH
        self.selected_text = ""
        self._drag_start_point = None
        self.highlight_store = HighlightStore()
        self.doc_key = None
        self.highlights = []
        self.active_highlight_id = None
        self.highlight_color = DEFAULT_COLOR
        self.highlight_rows = {}
        self.epub_book = None
        self.epub_extract_dir = None
        self.epub_font_scale = _clamp(
            float(self._state.get("epub_font_scale", 1.0)), 0.6, 2.2
        )
        self._epub_resume_fraction = 0.0
        self._epub_loading_resume = False
        self.webview = None
        self._webkit = None

        self.search_query = ""
        self.search_matches = []
        self.search_index = -1
        self.search_truncated = False

        self.theme = ThemeWatcher(on_reload=self._queue_redraw)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        root.append(self._build_topbar())

        self._paned = Gtk.Paned(
            orientation=Gtk.Orientation.HORIZONTAL,
            vexpand=True,
            hexpand=True,
        )
        self._sidebar_scroll = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            vscrollbar_policy=Gtk.PolicyType.AUTOMATIC,
        )
        self._sidebar_scroll.set_child(self._build_sidebar())
        self._sidebar_scroll.set_visible(bool(self._state.get("sidebar", True)))

        self._stack = Gtk.Stack(hexpand=True, vexpand=True)
        self._stack.add_named(self._build_shelf(), "shelf")
        self._stack.add_named(self._build_viewer(), "viewer")
        self._stack.add_named(self._build_epub_viewer(), "epub")
        self._stack.set_visible_child_name("shelf")

        self._paned.set_start_child(self._sidebar_scroll)
        self._paned.set_end_child(self._stack)
        self._paned.set_position(232)
        self._paned.set_resize_start_child(False)
        self._paned.set_shrink_start_child(False)
        self._paned.set_resize_end_child(True)
        self._paned.set_shrink_end_child(False)
        root.append(self._paned)
        root.append(self._build_footer())
        self.set_content(root)

        self._install_drop_target()
        self._install_keyboard()
        self.connect("close-request", self._on_close_request)
        self._refresh_library_views()
        self._refresh_controls()

    # -- chrome ---------------------------------------------------------

    def _build_topbar(self):
        bar = Gtk.CenterBox(css_classes=["rp-topbar"])

        left = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
        logo = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        logo.append(Gtk.Label(label="頁", css_classes=["rp-logo-mark"]))
        logo.append(Gtk.Label(label="RYOPAGES", css_classes=["rp-logo"]))
        left.append(logo)

        sidebar_button = Gtk.Button(
            icon_name="sidebar-show-symbolic",
            css_classes=["flat"],
            tooltip_text="Toggle sidebar (Ctrl+\\)",
        )
        sidebar_button.connect("clicked", lambda *_: self.toggle_sidebar())
        left.append(sidebar_button)

        shelf_button = Gtk.Button(
            icon_name="view-grid-symbolic",
            css_classes=["flat"],
            tooltip_text="Library shelf",
        )
        shelf_button.connect("clicked", lambda *_: self.show_shelf())
        left.append(shelf_button)
        bar.set_start_widget(left)

        self.path_label = Gtk.Label(label="OPEN PDF", ellipsize=Pango.EllipsizeMode.END)
        self.path_label.set_max_width_chars(46)
        self.path_button = Gtk.Button(
            css_classes=["rp-path"],
            tooltip_text="Open a PDF from anywhere (Ctrl+O)",
        )
        self.path_button.set_child(self.path_label)
        self.path_button.connect("clicked", lambda *_: self.open_dialog())
        bar.set_center_widget(self.path_button)

        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        search_button = Gtk.Button(
            icon_name="edit-find-symbolic",
            css_classes=["flat"],
            tooltip_text="Search text (Ctrl+F)",
        )
        search_button.connect("clicked", lambda *_: self.focus_search())
        actions.append(search_button)
        open_button = Gtk.Button(
            icon_name="document-open-symbolic",
            css_classes=["flat"],
            tooltip_text="Open PDF (Ctrl+O)",
        )
        open_button.connect("clicked", lambda *_: self.open_dialog())
        actions.append(open_button)
        bar.set_end_widget(actions)
        return bar

    def _section(self, number, name, kanji):
        box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=8,
            css_classes=["rp-section"],
        )
        box.append(Gtk.Label(label=number, css_classes=["rp-section-num"]))
        box.append(Gtk.Label(label=name))
        rule = Gtk.Box(hexpand=True, valign=Gtk.Align.CENTER, css_classes=["rp-rule"])
        box.append(rule)
        box.append(Gtk.Label(label=kanji, css_classes=["rp-section-kanji"]))
        return box

    def _meta(self, parent, label):
        parent.append(Gtk.Label(label=label, xalign=0, css_classes=["rp-meta-label"]))
        value = Gtk.Label(label="—", xalign=0, wrap=True, selectable=True,
                          css_classes=["rp-meta-value"])
        parent.append(value)
        return value

    def _build_sidebar(self):
        box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=4,
            css_classes=["rp-sidebar"],
        )
        box.set_size_request(232, -1)

        box.append(self._section("01", "DOCUMENT", "書"))
        self.doc_title_label = Gtk.Label(
            label="No PDF open",
            xalign=0,
            wrap=True,
            selectable=True,
            css_classes=["rp-doc-title"],
        )
        box.append(self.doc_title_label)
        self.doc_file_label = self._meta(box, "FILE")
        self.doc_pages_label = self._meta(box, "PAGES")
        self.doc_size_label = self._meta(box, "SIZE")
        self.doc_location_label = self._meta(box, "LOCATION")

        box.append(self._section("02", "OUTLINE", "目"))
        self.outline_scroll = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            vscrollbar_policy=Gtk.PolicyType.AUTOMATIC,
            css_classes=["rp-outline-scroll"],
        )
        self.outline_scroll.set_size_request(-1, 240)
        self.outline_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=1,
        )
        self.outline_scroll.set_child(self.outline_box)
        box.append(self.outline_scroll)
        self.outline_empty_label = Gtk.Label(
            label="No outline in this PDF",
            xalign=0,
            wrap=True,
            css_classes=["rp-hint"],
        )
        box.append(self.outline_empty_label)

        box.append(self._section("03", "PAGES", "画"))
        self.thumbnail_scroll = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            vscrollbar_policy=Gtk.PolicyType.AUTOMATIC,
            css_classes=["rp-thumbnail-scroll"],
        )
        self.thumbnail_scroll.set_size_request(-1, 300)
        self.thumbnail_flow = Gtk.FlowBox(
            homogeneous=False,
            column_spacing=8,
            row_spacing=8,
            min_children_per_line=2,
            max_children_per_line=2,
            selection_mode=Gtk.SelectionMode.NONE,
            valign=Gtk.Align.START,
            halign=Gtk.Align.START,
            hexpand=False,
        )
        self.thumbnail_scroll.set_child(self.thumbnail_flow)
        box.append(self.thumbnail_scroll)
        self.thumbnail_empty_label = Gtk.Label(
            label="Open a PDF to see page thumbnails",
            xalign=0,
            wrap=True,
            css_classes=["rp-hint"],
        )
        box.append(self.thumbnail_empty_label)

        box.append(self._section("04", "NAVIGATE", "頁"))
        nav_row = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=6,
            css_classes=["rp-control-row"],
        )
        self.prev_button = Gtk.Button(
            icon_name="go-previous-symbolic",
            css_classes=["rp-button"],
            tooltip_text="Previous page (Left / Page Up)",
        )
        self.prev_button.connect("clicked", lambda *_: self.previous_page())
        nav_row.append(self.prev_button)

        self.page_entry = Gtk.Entry(
            width_chars=4,
            max_width_chars=6,
            halign=Gtk.Align.CENTER,
            input_purpose=Gtk.InputPurpose.NUMBER,
            css_classes=["rp-entry"],
            tooltip_text="Page number",
        )
        self.page_entry.set_alignment(0.5)
        self.page_entry.connect("activate", self._on_page_entry_activate)
        nav_row.append(self.page_entry)

        self.page_total_label = Gtk.Label(label="/ —", css_classes=["rp-zoom-label"])
        nav_row.append(self.page_total_label)

        self.next_button = Gtk.Button(
            icon_name="go-next-symbolic",
            css_classes=["rp-button"],
            tooltip_text="Next page (Right / Page Down / Space)",
        )
        self.next_button.connect("clicked", lambda *_: self.next_page())
        nav_row.append(self.next_button)
        box.append(nav_row)
        box.append(Gtk.Label(
            label="← →  pages · Home / End  first / last",
            xalign=0,
            wrap=True,
            css_classes=["rp-hint"],
        ))

        box.append(self._section("05", "VIEW", "見"))
        zoom_row = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=6,
            css_classes=["rp-control-row"],
        )
        zoom_out = Gtk.Button(
            icon_name="zoom-out-symbolic",
            css_classes=["rp-button"],
            tooltip_text="Zoom out (Ctrl+-)",
        )
        zoom_out.connect("clicked", lambda *_: self.zoom_out())
        zoom_row.append(zoom_out)
        self.zoom_label = Gtk.Label(
            label="100%",
            hexpand=True,
            halign=Gtk.Align.CENTER,
            css_classes=["rp-zoom-label"],
        )
        zoom_row.append(self.zoom_label)
        zoom_in = Gtk.Button(
            icon_name="zoom-in-symbolic",
            css_classes=["rp-button"],
            tooltip_text="Zoom in (Ctrl++)",
        )
        zoom_in.connect("clicked", lambda *_: self.zoom_in())
        zoom_row.append(zoom_in)
        box.append(zoom_row)

        self.fit_width_button = Gtk.ToggleButton(
            label="FIT WIDTH",
            css_classes=["rp-button"],
            tooltip_text="Fit page width (F)",
        )
        self.fit_width_button.connect(
            "toggled",
            lambda button: button.get_active() and self.set_zoom_mode("fit-width"),
        )
        box.append(self.fit_width_button)

        self.fit_page_button = Gtk.ToggleButton(
            label="FIT PAGE",
            css_classes=["rp-button"],
            tooltip_text="Fit whole page",
        )
        self.fit_page_button.connect(
            "toggled",
            lambda button: button.get_active() and self.set_zoom_mode("fit-page"),
        )
        box.append(self.fit_page_button)

        actual_button = Gtk.Button(
            label="ACTUAL SIZE",
            css_classes=["rp-button"],
            tooltip_text="Actual size (Ctrl+0)",
        )
        actual_button.connect("clicked", lambda *_: self.set_zoom(1.0))
        box.append(actual_button)

        self.copy_selection_button = Gtk.Button(
            label="COPY SELECTED TEXT",
            css_classes=["rp-button"],
            tooltip_text="Copy selected text (Ctrl+C). Drag on a page to select; double-click a word, triple-click a line.",
        )
        self.copy_selection_button.connect(
            "clicked", lambda *_: self.copy_selected_text()
        )
        box.append(self.copy_selection_button)
        self.highlight_button = Gtk.Button(
            label="HIGHLIGHT SELECTION",
            css_classes=["rp-button"],
            tooltip_text="Highlight selected text (Ctrl+H)",
        )
        self.highlight_button.connect(
            "clicked", lambda *_: self.create_highlight()
        )
        box.append(self.highlight_button)
        color_row = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL, spacing=6,
            css_classes=["rp-control-row"],
        )
        self.highlight_color_buttons = {}
        for color_name in HIGHLIGHT_COLORS:
            button = Gtk.ToggleButton(
                label=color_name.upper(),
                css_classes=["rp-button", "rp-color-button"],
                tooltip_text=f"Highlight colour: {color_name}",
            )
            button.set_active(color_name == DEFAULT_COLOR)
            button.connect(
                "toggled",
                lambda btn, name=color_name: btn.get_active()
                and self._set_highlight_color(name),
            )
            self.highlight_color_buttons[color_name] = button
            color_row.append(button)
        box.append(color_row)
        self.selection_label = Gtk.Label(
            label="Drag on a page to select text",
            xalign=0,
            wrap=True,
            css_classes=["rp-hint"],
        )
        box.append(self.selection_label)

        box.append(self._section("06", "SEARCH", "探"))
        self.search_entry = Gtk.SearchEntry(
            placeholder_text="Search text",
            css_classes=["rp-search"],
        )
        self.search_entry.connect("search-changed", self._on_search_changed)
        self.search_entry.connect("activate", self._on_search_activate)
        search_keys = Gtk.EventControllerKey.new()
        search_keys.connect("key-pressed", self._on_search_key_pressed)
        self.search_entry.add_controller(search_keys)
        box.append(self.search_entry)

        search_row = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=6,
            css_classes=["rp-control-row"],
        )
        self.search_prev_button = Gtk.Button(
            icon_name="go-up-symbolic",
            css_classes=["rp-button"],
            tooltip_text="Previous match (Shift+F3)",
        )
        self.search_prev_button.connect("clicked", lambda *_: self.previous_match())
        search_row.append(self.search_prev_button)
        self.search_result_label = Gtk.Label(
            label="No search",
            hexpand=True,
            halign=Gtk.Align.CENTER,
            css_classes=["rp-search-result"],
        )
        search_row.append(self.search_result_label)
        self.search_next_button = Gtk.Button(
            icon_name="go-down-symbolic",
            css_classes=["rp-button"],
            tooltip_text="Next match (F3 / Enter)",
        )
        self.search_next_button.connect("clicked", lambda *_: self.next_match())
        search_row.append(self.search_next_button)
        self.search_clear_button = Gtk.Button(
            icon_name="edit-clear-symbolic",
            css_classes=["rp-button"],
            tooltip_text="Clear search (Esc)",
        )
        self.search_clear_button.connect("clicked", lambda *_: self.clear_search())
        search_row.append(self.search_clear_button)
        box.append(search_row)

        box.append(self._section("07", "HIGHLIGHTS", "印"))
        self.highlight_list = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=4,
        )
        box.append(self.highlight_list)
        self.highlight_empty_label = Gtk.Label(
            label="No highlights yet — select text, then Ctrl+H",
            xalign=0, wrap=True, css_classes=["rp-hint"],
        )
        box.append(self.highlight_empty_label)
        self.highlight_note_entry = Gtk.Entry(
            placeholder_text="Note for selected highlight",
            css_classes=["rp-search"],
        )
        self.highlight_note_entry.connect(
            "activate", lambda *_: self.save_highlight_note()
        )
        box.append(self.highlight_note_entry)
        note_row = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL, spacing=6,
            css_classes=["rp-control-row"],
        )
        self.highlight_note_button = Gtk.Button(
            label="SAVE NOTE", css_classes=["rp-button"],
        )
        self.highlight_note_button.connect(
            "clicked", lambda *_: self.save_highlight_note()
        )
        note_row.append(self.highlight_note_button)
        self.highlight_delete_button = Gtk.Button(
            label="DELETE", css_classes=["rp-button"],
            tooltip_text="Delete selected highlight (Delete)",
        )
        self.highlight_delete_button.connect(
            "clicked", lambda *_: self.delete_active_highlight()
        )
        note_row.append(self.highlight_delete_button)
        box.append(note_row)
        self.highlight_send_button = Gtk.Button(
            label="SEND TO RYONOTES", css_classes=["rp-button"],
            tooltip_text="Export selected highlight to the Ryonotes vault",
        )
        self.highlight_send_button.connect(
            "clicked", lambda *_: self.export_highlights(active_only=True)
        )
        box.append(self.highlight_send_button)
        self.highlight_export_button = Gtk.Button(
            label="EXPORT ALL TO RYONOTES", css_classes=["rp-button"],
            tooltip_text="Export all highlights for this PDF to the Ryonotes vault",
        )
        self.highlight_export_button.connect(
            "clicked", lambda *_: self.export_highlights()
        )
        box.append(self.highlight_export_button)

        box.append(self._section("08", "LIBRARY", "棚"))
        shelf_button = Gtk.Button(label="OPEN SHELF", css_classes=["rp-button"])
        shelf_button.connect("clicked", lambda *_: self.show_shelf())
        box.append(shelf_button)
        self.sidebar_recents = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=2,
        )
        box.append(self.sidebar_recents)
        box.append(Gtk.Label(
            label="Ctrl + scroll zooms. Drag a PDF anywhere onto the window to open it.",
            xalign=0,
            wrap=True,
            css_classes=["rp-hint"],
        ))

        spacer = Gtk.Box(vexpand=True)
        box.append(spacer)
        box.append(Gtk.Label(
            label="PDF + EPUB · PHASE 3",
            xalign=0,
            css_classes=["rp-hint", "rp-mono"],
        ))
        return box

    def _build_shelf(self):
        outer = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            vscrollbar_policy=Gtk.PolicyType.AUTOMATIC,
            hexpand=True,
            vexpand=True,
            css_classes=["rp-viewer"],
        )
        box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=16,
            css_classes=["rp-shelf"],
        )

        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        title_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        title_box.append(Gtk.Label(
            label="頁  RYOPAGES",
            xalign=0,
            css_classes=["rp-shelf-title"],
        ))
        title_box.append(Gtk.Label(
            label="Your PDFs can live anywhere. Pick up where you left off.",
            xalign=0,
            wrap=True,
            css_classes=["rp-empty-sub"],
        ))
        header.append(title_box)
        header.append(Gtk.Box(hexpand=True))
        open_button = Gtk.Button(label="OPEN PDF", css_classes=["rp-button"])
        open_button.set_valign(Gtk.Align.CENTER)
        open_button.connect("clicked", lambda *_: self.open_dialog())
        header.append(open_button)
        box.append(header)

        box.append(self._section("01", "RECENT DOCUMENTS", "棚"))
        self.shelf_empty_label = Gtk.Label(
            label="No PDFs yet. Open one with Ctrl+O, drag and drop, or `ryopages file.pdf`.",
            xalign=0,
            wrap=True,
            css_classes=["rp-empty-sub"],
        )
        box.append(self.shelf_empty_label)

        self.shelf_flow = Gtk.FlowBox(
            homogeneous=False,
            column_spacing=14,
            row_spacing=14,
            min_children_per_line=1,
            max_children_per_line=5,
            selection_mode=Gtk.SelectionMode.NONE,
            valign=Gtk.Align.START,
            halign=Gtk.Align.START,
            hexpand=False,
        )
        box.append(self.shelf_flow)
        outer.set_child(box)
        return outer

    def _build_viewer(self):
        self.canvas = Gtk.DrawingArea(
            hexpand=True,
            vexpand=True,
            css_classes=["rp-canvas"],
        )
        self.canvas.set_draw_func(self._draw_page)
        self.canvas.connect("resize", self._on_canvas_resize)
        self.canvas.set_cursor_from_name("text")
        drag = Gtk.GestureDrag.new()
        drag.set_button(1)
        drag.connect("drag-begin", self._on_selection_drag_begin)
        drag.connect("drag-update", self._on_selection_drag_update)
        drag.connect("drag-end", self._on_selection_drag_end)
        self.canvas.add_controller(drag)
        click = Gtk.GestureClick.new()
        click.set_button(1)
        click.connect("pressed", self._on_canvas_click)
        self.canvas.add_controller(click)

        self.scroller = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.AUTOMATIC,
            vscrollbar_policy=Gtk.PolicyType.AUTOMATIC,
            hexpand=True,
            vexpand=True,
            css_classes=["rp-viewer"],
        )
        self.scroller.set_child(self.canvas)
        self.scroller.get_vadjustment().connect(
            "value-changed", lambda *_: self._on_scroll_changed()
        )
        self.scroller.get_hadjustment().connect(
            "value-changed", lambda *_: self._schedule_save_position()
        )

        scroll_controller = Gtk.EventControllerScroll.new(
            Gtk.EventControllerScrollFlags.VERTICAL
        )
        scroll_controller.connect("scroll", self._on_scroll)
        self.scroller.add_controller(scroll_controller)
        return self.scroller

    def _build_footer(self):
        footer = Gtk.CenterBox(css_classes=["rp-footer"])
        self.status_label = Gtk.Label(label="LIBRARY", xalign=0)
        footer.set_start_widget(self.status_label)
        self.footer_page_label = Gtk.Label(label="NO DOCUMENT")
        footer.set_center_widget(self.footer_page_label)
        footer.set_end_widget(Gtk.Label(label="頁  |||||  RYOPAGES"))
        return footer

    # -- library shelf ----------------------------------------------------

    def show_shelf(self):
        self._save_position()
        self._refresh_library_views()
        self._stack.set_visible_child_name("shelf")
        self.set_title(APP_NAME)
        self.status_label.set_label("LIBRARY")
        self._refresh_controls()

    def _refresh_library_views(self):
        self._refresh_shelf()
        self._refresh_sidebar_recents()

    def _clear_box(self, box):
        child = box.get_first_child()
        while child is not None:
            next_child = child.get_next_sibling()
            box.remove(child)
            child = next_child

    def _refresh_shelf(self):
        if not hasattr(self, "shelf_flow"):
            return
        self._clear_box(self.shelf_flow)
        records = self.library.recents(24)
        self.shelf_empty_label.set_visible(not records)
        for record in records:
            flow_child = Gtk.FlowBoxChild()
            flow_child.set_child(self._make_shelf_card(record))
            flow_child.set_halign(Gtk.Align.START)
            flow_child.set_valign(Gtk.Align.START)
            flow_child.set_hexpand(False)
            self.shelf_flow.append(flow_child)

    def _make_shelf_card(self, record):
        path = Path(str(record.get("path", ""))).expanduser()
        exists = path.is_file()
        page_count = int(record.get("page_count", 0) or 0)
        last_page = int(record.get("last_page", 0) or 0)
        if page_count > 0:
            last_page = _clamp(last_page, 0, page_count - 1)
            progress = f"Page {last_page + 1} / {page_count} · {round((last_page + 1) * 100 / page_count)}%"
        else:
            progress = "Not started"

        card = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=6,
            css_classes=["rp-card"] if exists else ["rp-card", "rp-card-missing"],
        )
        card.set_size_request(210, -1)
        card.set_halign(Gtk.Align.START)
        card.set_hexpand(False)

        main_button = Gtk.Button(css_classes=["rp-card-main"])
        main_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        main_box.set_size_request(186, -1)
        thumbnail = ensure_thumbnail(record) if exists else None
        if thumbnail is not None:
            pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(
                str(thumbnail), 164, 205, True
            )
            picture = Gtk.Picture.new_for_pixbuf(pixbuf)
            picture.set_content_fit(Gtk.ContentFit.CONTAIN)
            picture.set_can_shrink(True)
            picture.set_size_request(164, 205)
            picture.set_halign(Gtk.Align.CENTER)
            main_box.append(picture)
        else:
            placeholder = Gtk.Label(label="頁", css_classes=["rp-card-placeholder"])
            placeholder.set_size_request(164, 205)
            main_box.append(placeholder)

        title = Gtk.Label(
            label=str(record.get("title") or path.stem),
            xalign=0,
            wrap=True,
            ellipsize=Pango.EllipsizeMode.END,
            css_classes=["rp-card-title"],
        )
        title.set_lines(2)
        title.set_width_chars(18)
        title.set_max_width_chars(18)
        main_box.append(title)

        location = _display_path(path.parent) if str(path.parent) else ""
        opened = _relative_time(record.get("last_opened"))
        meta_text = " · ".join(part for part in [location, opened] if part)
        if not exists:
            meta_text = "Missing file"
        meta_label = Gtk.Label(
            label=meta_text,
            xalign=0,
            wrap=True,
            ellipsize=Pango.EllipsizeMode.END,
            css_classes=["rp-card-meta"],
        )
        meta_label.set_max_width_chars(22)
        main_box.append(meta_label)
        main_button.set_child(main_box)
        main_button.set_tooltip_text(str(path))
        main_button.connect(
            "clicked",
            lambda *_args, p=path, ok=exists: self._open_recent(p, ok),
        )
        card.append(main_button)

        footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        footer.append(Gtk.Label(
            label=progress,
            xalign=0,
            hexpand=True,
            css_classes=["rp-card-progress"],
        ))
        remove_button = Gtk.Button(
            icon_name="window-close-symbolic",
            css_classes=["flat", "rp-card-remove"],
            tooltip_text="Remove from recents",
        )
        remove_button.connect(
            "clicked",
            lambda *_args, p=str(path): self._remove_recent(p),
        )
        footer.append(remove_button)
        card.append(footer)
        return card

    def _open_recent(self, path, exists):
        if not exists:
            self._show_error("PDF missing", f"Ryopages could not find:\n{path}")
            self.status_label.set_label("MISSING FILE")
            return
        self.open_path(path)

    def _remove_recent(self, path_value):
        self.library.remove(path_value)
        self._refresh_library_views()
        self.status_label.set_label("REMOVED FROM RECENTS")

    def _refresh_sidebar_recents(self):
        if not hasattr(self, "sidebar_recents"):
            return
        self._clear_box(self.sidebar_recents)
        records = self.library.recents(6)
        if not records:
            self.sidebar_recents.append(Gtk.Label(
                label="No recents yet",
                xalign=0,
                css_classes=["rp-hint"],
            ))
            return
        for record in records:
            path = Path(str(record.get("path", ""))).expanduser()
            page_count = int(record.get("page_count", 0) or 0)
            last_page = int(record.get("last_page", 0) or 0)
            page_text = f"p. {last_page + 1}/{page_count}" if page_count else ""
            label = Gtk.Label(
                label=str(record.get("title") or path.stem),
                xalign=0,
                ellipsize=Pango.EllipsizeMode.END,
                hexpand=True,
            )
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            row.append(label)
            row.append(Gtk.Label(label=page_text, css_classes=["rp-recent-page"]))
            button = Gtk.Button(css_classes=["rp-recent-row"])
            button.set_child(row)
            button.set_tooltip_text(str(path))
            button.connect(
                "clicked",
                lambda *_args, p=path: self._open_recent(p, p.is_file()),
            )
            self.sidebar_recents.append(button)

    # -- opening documents ------------------------------------------------

    def open_dialog(self):
        dialog = Gtk.FileDialog(title="Open PDF or EPUB", modal=True)
        pdf_filter = Gtk.FileFilter(name="PDF documents")
        pdf_filter.add_mime_type("application/pdf")
        pdf_filter.add_pattern("*.pdf")
        pdf_filter.add_mime_type("application/epub+zip")
        pdf_filter.add_pattern("*.epub")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(pdf_filter)
        dialog.set_filters(filters)
        dialog.set_default_filter(pdf_filter)
        dialog.set_initial_folder(Gio.File.new_for_path(str(Path.home())))
        dialog.open(self, None, self._on_open_dialog_finished)

    def _on_open_dialog_finished(self, dialog, result):
        try:
            gfile = dialog.open_finish(result)
        except GLib.Error:
            return
        if gfile is not None:
            self.open_gfile(gfile)

    def open_path(self, path):
        return self.open_gfile(
            Gio.File.new_for_path(str(Path(path).expanduser()))
        )

    def open_gfile(self, gfile):
        path_value = gfile.get_path()
        path = Path(path_value) if path_value else None
        if path is not None and path.suffix.lower() == ".epub":
            if (
                self.epub_book is not None
                and self.file_path is not None
                and path.expanduser().resolve()
                == self.file_path.expanduser().resolve()
            ):
                self._stack.set_visible_child_name("epub")
                return True
            return self.open_epub(path)
        self.epub_book = None

        if (
            self.document is not None
            and path is not None
            and self.file_path is not None
            and path.expanduser().resolve() == self.file_path.expanduser().resolve()
        ):
            self._stack.set_visible_child_name("viewer")
            self.status_label.set_label("PDF OPEN")
            return True

        self._save_position()
        try:
            document = Poppler.Document.new_from_gfile(gfile, None, None)
            page_count = document.get_n_pages()
            if page_count <= 0:
                raise GLib.Error("This PDF has no pages.")
        except Exception as error:
            self._show_error("Could not open PDF", str(error))
            self.status_label.set_label("OPEN FAILED")
            return False

        metadata_title = (document.get_title() or "").strip()
        title = metadata_title or (path.stem if path else "Untitled PDF")
        existing = self.library.get(path) if path is not None else None
        record = None
        if path is not None:
            record = self.library.touch_opened(path, title, page_count)
            ensure_thumbnail(record)

        self._restoring = True
        try:
            self.document = document
            self.file_path = path
            self.document_title = title
            self.page_sizes = []
            for index in range(page_count):
                page_width, page_height = document.get_page(index).get_size()
                self.page_sizes.append((max(page_width, 1.0), max(page_height, 1.0)))
            self._page_surface_cache.clear()
            self._page_surface_scale = None
            self.outline_entries = self._extract_outline(document)
            self.outline_collapsed = {
                entry["id"]
                for entry in self.outline_entries
                if entry["has_children"] and entry["depth"] >= 2 and not entry["is_open"]
            }
            self.active_outline_id = None
            if existing is not None and record is not None:
                self.page_index = _clamp(
                    int(record.get("last_page", 0) or 0), 0, page_count - 1
                )
                zoom_mode = record.get("zoom_mode", self.zoom_mode)
                if zoom_mode in {"fit-width", "fit-page", "manual"}:
                    self.zoom_mode = zoom_mode
                self.zoom = _clamp(
                    float(record.get("zoom", self.zoom) or self.zoom),
                    MIN_ZOOM,
                    MAX_ZOOM,
                )
                self._pending_scroll = (
                    float(record.get("scroll_x", 0.0) or 0.0),
                    float(record.get("scroll_y", 0.0) or 0.0),
                )
                self._pending_scroll_is_continuous = (
                    record.get("scroll_mode") == "continuous"
                )
            else:
                self.page_index = 0
                self._pending_scroll = (0.0, 0.0)
                self._pending_scroll_is_continuous = True
            self.effective_zoom = self.zoom
            self._clear_search_state(clear_entry=True)
            self.selection_start = None
            self.selection_end = None
            self.selected_text = ""
        finally:
            self._restoring = False

        self._stack.set_visible_child_name("viewer")
        self.set_title(f"{path.name if path else self.document_title} — {APP_NAME}")
        self.path_label.set_label(path.name if path else self.document_title)
        self.status_label.set_label("RESUMED" if existing else "PDF OPEN")
        self._refresh_document_labels()
        self._refresh_outline()
        self._refresh_thumbnails()
        self._load_highlights()
        self._refresh_library_views()
        self._refresh_controls()
        GLib.idle_add(self._after_open)
        return True

    def _after_open(self):
        self._update_canvas_size()
        self.canvas.queue_draw()
        if self._pending_scroll is not None:
            self._pending_scroll_attempts = 0
            GLib.timeout_add(120, self._apply_pending_scroll)
        else:
            self._save_position()
        return False

    def _apply_pending_scroll(self):
        if self._pending_scroll is None or self.document is None:
            return False
        self._update_canvas_size()
        scroll_x, scroll_y = self._pending_scroll
        if not self._pending_scroll_is_continuous and self.page_offsets:
            # Phase 1 saved scroll within a single page; Phase 1.5 scrolls
            # the whole document, so translate it into document coordinates.
            page_index = _clamp(self.page_index, 0, len(self.page_offsets) - 1)
            scroll_y = self.page_offsets[page_index] + scroll_y
            self._pending_scroll = (scroll_x, scroll_y)
            self._pending_scroll_is_continuous = True
        vadjustment = self.scroller.get_vadjustment()
        max_scroll_y = max(
            vadjustment.get_lower(),
            vadjustment.get_upper() - vadjustment.get_page_size(),
        )
        # The adjustment range lags the canvas content size by a layout pass;
        # wait for it instead of clamping the resumed scroll to zero.
        if scroll_y > max_scroll_y + 2 and self._pending_scroll_attempts < 12:
            self._pending_scroll_attempts += 1
            GLib.timeout_add(100, self._apply_pending_scroll)
            return False
        self._pending_scroll = None
        self._restoring = True
        try:
            self._set_scroll(scroll_x, scroll_y)
        finally:
            self._restoring = False
        self._on_scroll_changed()
        self.canvas.queue_draw()
        self._save_position()
        return False

    def _refresh_document_labels(self):
        if self.epub_book is not None:
            self.doc_title_label.set_label(self.document_title)
            author = self.epub_book.author or "EPUB"
            self.doc_file_label.set_label(author)
            self.doc_pages_label.set_label(
                f"{len(self.epub_book.chapters)} chapters"
            )
            if self.file_path and self.file_path.is_file():
                self.doc_size_label.set_label(
                    _format_size(self.file_path.stat().st_size)
                )
                self.doc_location_label.set_label(
                    _display_path(self.file_path.parent)
                )
            return
        if self.document is None:
            self.doc_title_label.set_label("No book open")
            self.doc_file_label.set_label("—")
            self.doc_pages_label.set_label("—")
            self.doc_size_label.set_label("—")
            self.doc_location_label.set_label("—")
            return
        self.doc_title_label.set_label(self.document_title)
        self.doc_file_label.set_label(self.file_path.name if self.file_path else "—")
        self.doc_pages_label.set_label(str(self.document.get_n_pages()))
        if self.file_path and self.file_path.is_file():
            self.doc_size_label.set_label(_format_size(self.file_path.stat().st_size))
            self.doc_location_label.set_label(_display_path(self.file_path.parent))
        else:
            self.doc_size_label.set_label("—")
            self.doc_location_label.set_label("—")

    def _show_error(self, heading, body):
        try:
            dialog = Adw.AlertDialog.new(heading, body)
            dialog.add_response("ok", "OK")
            dialog.set_default_response("ok")
            dialog.present(self)
        except Exception:
            self.status_label.set_label(heading.upper())

    # -- resume -------------------------------------------------------------

    def _schedule_save_position(self):
        if self._restoring or self.document is None or self.file_path is None:
            return
        if self._save_timer is not None:
            GLib.source_remove(self._save_timer)
        self._save_timer = GLib.timeout_add(400, self._save_position_timer)

    def _save_position_timer(self):
        self._save_timer = None
        self._save_position()
        return False

    def _save_position(self):
        if self.epub_book is not None:
            self._save_epub_position()
            return
        if (
            self._restoring
            or self._pending_scroll is not None
            or self.document is None
            or self.file_path is None
        ):
            return
        if not hasattr(self, "scroller"):
            return
        self.library.update_position(
            self.file_path,
            page=self.page_index,
            page_count=self.page_count(),
            zoom_mode=self.zoom_mode,
            zoom=self.zoom,
            scroll_x=self.scroller.get_hadjustment().get_value(),
            scroll_y=self.scroller.get_vadjustment().get_value(),
        )

    def _set_scroll(self, scroll_x, scroll_y):
        hadjustment = self.scroller.get_hadjustment()
        vadjustment = self.scroller.get_vadjustment()
        hadjustment.set_value(
            _clamp(scroll_x, hadjustment.get_lower(),
                   max(hadjustment.get_lower(),
                       hadjustment.get_upper() - hadjustment.get_page_size()))
        )
        vadjustment.set_value(
            _clamp(scroll_y, vadjustment.get_lower(),
                   max(vadjustment.get_lower(),
                       vadjustment.get_upper() - vadjustment.get_page_size()))
        )

    # -- page and zoom controls -------------------------------------------

    def page_count(self):
        if self.epub_book is not None:
            return len(self.epub_book.chapters)
        return self.document.get_n_pages() if self.document is not None else 0

    def set_page(self, index, reset_scroll=True):
        if self.epub_book is not None:
            self.goto_epub_chapter(index)
            return
        if self.document is None:
            return
        self.page_index = _clamp(int(index), 0, self.page_count() - 1)
        self._stack.set_visible_child_name("viewer")
        self._update_canvas_size()
        if reset_scroll and self.page_offsets:
            target_y = self.page_offsets[self.page_index] - PAGE_PADDING / 2
            self._scroll_to(target_y=target_y)
        self._refresh_controls()
        self._update_outline_active()
        self._update_active_thumbnail(force=True)
        self.canvas.queue_draw()
        self._schedule_save_position()

    def previous_page(self):
        self.set_page(self.page_index - 1)

    def next_page(self):
        self.set_page(self.page_index + 1)

    def _on_page_entry_activate(self, entry):
        try:
            page_number = int(entry.get_text().strip())
        except ValueError:
            self._refresh_controls()
            return
        self.set_page(page_number - 1)

    def _capture_reading_anchor(self):
        if self.document is None or not self.page_offsets:
            return None
        viewport_height = self.scroller.get_height() or 800
        probe = self.scroller.get_vadjustment().get_value() + viewport_height * 0.35
        page_index = self._page_at_position(probe)
        offset = self.page_offsets[page_index]
        height = max(self.page_rendered_heights[page_index], 1.0)
        fraction = _clamp((probe - offset) / height, 0.0, 1.0)
        return (page_index, fraction)

    def _restore_reading_anchor(self, anchor):
        if anchor is None or not self.page_offsets:
            return False
        page_index, fraction = anchor
        page_index = _clamp(page_index, 0, len(self.page_offsets) - 1)
        viewport_height = self.scroller.get_height() or 800
        target_y = (
            self.page_offsets[page_index]
            + fraction * self.page_rendered_heights[page_index]
            - viewport_height * 0.35
        )
        self._scroll_to(target_y=target_y)
        return False

    def set_zoom_mode(self, mode):
        anchor = self._capture_reading_anchor()
        self.zoom_mode = mode
        self._update_canvas_size()
        self._refresh_controls()
        self.canvas.queue_draw()
        GLib.timeout_add(60, lambda: self._restore_reading_anchor(anchor))
        self._schedule_save_position()

    def set_zoom(self, value):
        if self.epub_book is not None:
            self.epub_font_scale = _clamp(float(value), 0.6, 2.2)
            self.effective_zoom = self.epub_font_scale
            self._apply_epub_style()
            self._refresh_controls()
            self._schedule_save_position()
            return
        anchor = self._capture_reading_anchor()
        self.zoom_mode = "manual"
        self.zoom = _clamp(float(value), MIN_ZOOM, MAX_ZOOM)
        self.effective_zoom = self.zoom
        self._update_canvas_size()
        self._refresh_controls()
        self.canvas.queue_draw()
        GLib.timeout_add(60, lambda: self._restore_reading_anchor(anchor))
        self._schedule_save_position()

    def zoom_in(self):
        if self.epub_book is not None:
            self.set_zoom(self.epub_font_scale * 1.12)
        else:
            self.set_zoom(self.effective_zoom * 1.2)

    def zoom_out(self):
        if self.epub_book is not None:
            self.set_zoom(self.epub_font_scale / 1.12)
        else:
            self.set_zoom(self.effective_zoom / 1.2)

    def _current_page_size(self):
        if self.page_sizes:
            index = _clamp(self.page_index, 0, len(self.page_sizes) - 1)
            return self.page_sizes[index]
        return (612.0, 792.0)

    def _compute_scale(self, viewport_width, viewport_height):
        if not self.page_sizes:
            return self.zoom
        max_width = max(size[0] for size in self.page_sizes)
        max_height = max(size[1] for size in self.page_sizes)
        if self.zoom_mode == "fit-width":
            if viewport_width > PAGE_PADDING + 40:
                return _clamp(
                    (viewport_width - PAGE_PADDING) / max_width,
                    MIN_ZOOM,
                    MAX_ZOOM,
                )
            return self.effective_zoom
        if self.zoom_mode == "fit-page":
            if viewport_width > PAGE_PADDING and viewport_height > PAGE_PADDING:
                return _clamp(
                    min(
                        (viewport_width - PAGE_PADDING) / max_width,
                        (viewport_height - PAGE_PADDING) / max_height,
                    ),
                    MIN_ZOOM,
                    MAX_ZOOM,
                )
            return self.effective_zoom
        return self.zoom

    def _update_canvas_size(self):
        if not hasattr(self, "canvas"):
            return False
        if self.document is None or not self.page_sizes:
            self.canvas.set_content_width(0)
            self.canvas.set_content_height(0)
            self.page_offsets = []
            self.page_rendered_heights = []
            self.document_height = 0
            return False

        viewport_width = self.scroller.get_width() or self.canvas.get_width()
        viewport_height = self.scroller.get_height() or self.canvas.get_height()
        self.effective_zoom = self._compute_scale(viewport_width, viewport_height)
        scale = self.effective_zoom
        if (
            self._page_surface_scale is not None
            and abs(scale - self._page_surface_scale) > 0.001
        ):
            self._page_surface_cache.clear()
        self._page_surface_scale = scale

        self.page_offsets = []
        self.page_rendered_heights = []
        y = PAGE_PADDING / 2
        for _page_width, page_height in self.page_sizes:
            rendered_height = page_height * scale
            self.page_offsets.append(y)
            self.page_rendered_heights.append(rendered_height)
            y += rendered_height + PAGE_GAP
        self.document_height = int(math.ceil(y - PAGE_GAP + PAGE_PADDING / 2))

        if self.zoom_mode == "manual":
            max_width = max(size[0] for size in self.page_sizes)
            self.canvas.set_content_width(
                int(math.ceil(max_width * scale + PAGE_PADDING))
            )
        else:
            self.canvas.set_content_width(0)
        self.canvas.set_content_height(self.document_height)
        self._refresh_zoom_label()
        return False

    def _on_canvas_resize(self, _area, width, _height):
        if self.document is None or self.zoom_mode == "manual":
            return
        if width > 100 and abs(width - self._last_canvas_width) > 2:
            anchor = self._capture_reading_anchor()
            self._last_canvas_width = width
            GLib.idle_add(self._update_canvas_size)
            if anchor is not None:
                GLib.timeout_add(80, lambda: self._restore_reading_anchor(anchor))

    def _page_at_position(self, y):
        if not self.page_offsets:
            return 0
        index = bisect.bisect_right(self.page_offsets, y) - 1
        return _clamp(index, 0, len(self.page_offsets) - 1)

    def _on_scroll_changed(self):
        if self.document is not None and self.page_offsets and not self._restoring:
            viewport_height = self.scroller.get_height() or 800
            probe = (
                self.scroller.get_vadjustment().get_value()
                + viewport_height * 0.35
            )
            page_index = self._page_at_position(probe)
            if page_index != self.page_index:
                self.page_index = page_index
                self._refresh_controls()
                self._update_active_thumbnail(force=True)
            self._update_outline_active()
        self._schedule_save_position()

    def _scroll_to(self, target_x=None, target_y=None, attempts=0):
        if not hasattr(self, "scroller"):
            return False
        vadjustment = self.scroller.get_vadjustment()
        max_scroll_y = max(
            vadjustment.get_lower(),
            vadjustment.get_upper() - vadjustment.get_page_size(),
        )
        if (
            target_y is not None
            and target_y > max_scroll_y + 2
            and attempts < 12
            and self.document_height > vadjustment.get_upper()
        ):
            GLib.timeout_add(
                80,
                lambda: self._scroll_to(target_x, target_y, attempts + 1),
            )
            return False
        current_x = self.scroller.get_hadjustment().get_value()
        current_y = vadjustment.get_value()
        self._restoring = True
        try:
            self._set_scroll(
                current_x if target_x is None else target_x,
                current_y if target_y is None else target_y,
            )
        finally:
            self._restoring = False
        self._on_scroll_changed()
        self.canvas.queue_draw()
        return False

    def _reset_scroll(self):
        if not hasattr(self, "scroller"):
            return
        self.scroller.get_vadjustment().set_value(0)
        self.scroller.get_hadjustment().set_value(0)

    def _refresh_zoom_label(self):
        if hasattr(self, "zoom_label"):
            self.zoom_label.set_label(f"{round(self.effective_zoom * 100)}%")

    def _refresh_controls(self):
        if not hasattr(self, "page_entry"):
            return
        self._updating_controls = True
        try:
            has_document = self.document is not None or self.epub_book is not None
            self.prev_button.set_sensitive(has_document and self.page_index > 0)
            self.next_button.set_sensitive(
                has_document and self.page_index < self.page_count() - 1
            )
            self.page_entry.set_sensitive(has_document)
            self.page_entry.set_text(str(self.page_index + 1) if has_document else "")
            self.page_total_label.set_label(
                f"/ {self.page_count()}" if has_document else "/ —"
            )
            self.fit_width_button.set_active(self.zoom_mode == "fit-width")
            self.fit_page_button.set_active(self.zoom_mode == "fit-page")
            self._refresh_zoom_label()
            self._refresh_search_controls()
            self._refresh_selection_controls()
            if self.epub_book is not None:
                progress = round(
                    100 * (self.page_index + 1) / max(self.page_count(), 1)
                )
                self.footer_page_label.set_label(
                    f"CHAPTER {self.page_index + 1} / {self.page_count()}  ·  "
                    f"{progress}%  ·  FONT {round(self.epub_font_scale * 100)}%"
                )
            elif has_document:
                self.footer_page_label.set_label(
                    f"PAGE {self.page_index + 1} / {self.page_count()}  ·  "
                    f"{round(self.effective_zoom * 100)}%"
                )
            else:
                self.footer_page_label.set_label("NO DOCUMENT")
        finally:
            self._updating_controls = False

    # -- outline ------------------------------------------------------------

    def _extract_outline(self, document):
        entries = []
        try:
            iterator = Poppler.IndexIter.new(document)
        except Exception:
            return entries
        if iterator is None:
            return entries

        def walk(iterable, depth, parent_id):
            index = 0
            while iterable is not None and len(entries) < 1000 and depth <= 8:
                entry_id = f"{parent_id}.{index}" if parent_id else str(index)
                title = ""
                page_index = None
                dest_top = None
                dest_left = None
                try:
                    action = iterable.get_action()
                    title = (action.any.title or "").strip()
                    dest = action.goto_dest.dest
                    if dest is not None and dest.page_num > 0:
                        page_index = int(dest.page_num) - 1
                        dest_top = float(dest.top) if dest.change_top else None
                        dest_left = float(dest.left) if dest.change_left else None
                except Exception:
                    pass
                try:
                    child = iterable.get_child()
                except Exception:
                    child = None
                entries.append(
                    {
                        "id": entry_id,
                        "title": title or "Untitled section",
                        "page": page_index,
                        "top": dest_top,
                        "left": dest_left,
                        "depth": depth,
                        "has_children": child is not None,
                        "is_open": bool(iterable.is_open()),
                    }
                )
                if child is not None:
                    walk(child, depth + 1, entry_id)
                index += 1
                try:
                    if not iterable.next():
                        break
                except Exception:
                    break

        walk(iterator, 0, "")
        return entries

    def _outline_visible_entries(self):
        visible = []
        collapsed_prefixes = []
        for entry in self.outline_entries:
            entry_id = entry["id"]
            if any(
                entry_id.startswith(prefix + ".")
                for prefix in collapsed_prefixes
            ):
                continue
            visible.append(entry)
            if entry_id in self.outline_collapsed:
                collapsed_prefixes.append(entry_id)
        return visible

    def _refresh_outline(self):
        if not hasattr(self, "outline_box"):
            return
        self._clear_box(self.outline_box)
        self.outline_rows = {}
        has_outline = bool(self.outline_entries)
        self.outline_scroll.set_visible(has_outline)
        self.outline_empty_label.set_visible(not has_outline)
        if self.document is None and self.epub_book is None:
            self.outline_empty_label.set_label("Open a book to see its outline")
            return
        if not has_outline:
            self.outline_empty_label.set_label("No outline in this book")
            return

        for entry in self._outline_visible_entries():
            row = Gtk.Box(
                orientation=Gtk.Orientation.HORIZONTAL,
                spacing=2,
                css_classes=["rp-outline-row"],
            )
            row.set_margin_start(entry["depth"] * 14)
            if entry["has_children"]:
                toggle = Gtk.Button(
                    label="▸" if entry["id"] in self.outline_collapsed else "▾",
                    css_classes=["flat", "rp-outline-toggle"],
                    tooltip_text="Expand/collapse section",
                )
                toggle.connect(
                    "clicked",
                    lambda *_args, entry_id=entry["id"]: self._toggle_outline(entry_id),
                )
                row.append(toggle)
            else:
                spacer = Gtk.Label(label="·", css_classes=["rp-outline-toggle"])
                row.append(spacer)

            title = Gtk.Label(
                label=entry["title"],
                xalign=0,
                ellipsize=Pango.EllipsizeMode.END,
                hexpand=True,
            )
            page_label = Gtk.Label(
                label=str(entry["page"] + 1) if entry["page"] is not None else "",
                css_classes=["rp-outline-page"],
            )
            content = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            content.append(title)
            content.append(page_label)
            button = Gtk.Button(css_classes=["rp-outline-button"])
            button.set_child(content)
            button.set_hexpand(True)
            button.set_tooltip_text(entry["title"])
            button.set_sensitive(entry["page"] is not None)
            button.connect(
                "clicked",
                lambda *_args, e=entry: self._jump_to_outline(e),
            )
            row.append(button)
            self.outline_box.append(row)
            self.outline_rows[entry["id"]] = row
        self._update_outline_active(force=True)

    def _toggle_outline(self, entry_id):
        if entry_id in self.outline_collapsed:
            self.outline_collapsed.remove(entry_id)
        else:
            self.outline_collapsed.add(entry_id)
        self._refresh_outline()

    def _outline_entry_position(self, entry):
        page_index = entry.get("page")
        if page_index is None or not self.page_offsets:
            return None
        page_index = _clamp(int(page_index), 0, len(self.page_offsets) - 1)
        y = self.page_offsets[page_index]
        dest_top = entry.get("top")
        if dest_top:
            page_height = self.page_sizes[page_index][1]
            y += max(0.0, page_height - float(dest_top)) * self.effective_zoom
        return y

    def _jump_to_outline(self, entry):
        if self.epub_book is not None:
            if entry.get("page") is not None:
                fragment = urlparse(entry.get("href", "")).fragment or None
                self.goto_epub_chapter(entry["page"], fragment=fragment)
                self.status_label.set_label("CONTENTS")
            return
        position = self._outline_entry_position(entry)
        if position is None:
            return
        self._stack.set_visible_child_name("viewer")
        self.page_index = _clamp(
            int(entry["page"]), 0, max(self.page_count() - 1, 0)
        )
        self._scroll_to(target_y=position - PAGE_PADDING / 2)
        self._refresh_controls()
        self._update_outline_active(force=True)
        self.status_label.set_label("OUTLINE")
        self._schedule_save_position()

    def _update_outline_active(self, force=False):
        if not self.outline_entries or not self.page_offsets:
            return
        viewport_height = self.scroller.get_height() or 800
        probe = self.scroller.get_vadjustment().get_value() + viewport_height * 0.35
        active_id = None
        for entry in self.outline_entries:
            position = self._outline_entry_position(entry)
            if position is not None and position <= probe + 2:
                active_id = entry["id"]
        if not force and active_id == self.active_outline_id:
            return
        self.active_outline_id = active_id
        for entry_id, row in self.outline_rows.items():
            if entry_id == active_id:
                row.add_css_class("rp-outline-active")
            else:
                row.remove_css_class("rp-outline-active")

    # -- page thumbnails ------------------------------------------------------

    def _refresh_thumbnails(self):
        if not hasattr(self, "thumbnail_flow"):
            return
        self._thumbnail_generation += 1
        generation = self._thumbnail_generation
        self._clear_box(self.thumbnail_flow)
        self.thumbnail_rows = {}
        self.thumbnail_pictures = {}
        self._thumbnail_queue = []
        has_document = self.document is not None and self.file_path is not None
        self.thumbnail_scroll.set_visible(has_document)
        self.thumbnail_empty_label.set_visible(not has_document)
        if not has_document:
            return

        for page_index in range(self.page_count()):
            card = Gtk.Box(
                orientation=Gtk.Orientation.VERTICAL,
                spacing=4,
                css_classes=["rp-thumbnail-card"],
            )
            placeholder = Gtk.Label(
                label="頁",
                css_classes=["rp-thumbnail-placeholder"],
            )
            placeholder.set_size_request(82, 116)
            card.append(placeholder)
            card.append(Gtk.Label(
                label=str(page_index + 1),
                halign=Gtk.Align.CENTER,
                css_classes=["rp-thumbnail-page"],
            ))
            button = Gtk.Button(css_classes=["rp-thumbnail-button"])
            button.set_child(card)
            button.set_tooltip_text(f"Go to page {page_index + 1}")
            button.connect(
                "clicked",
                lambda *_args, index=page_index: self.set_page(index),
            )
            flow_child = Gtk.FlowBoxChild()
            flow_child.set_child(button)
            flow_child.set_halign(Gtk.Align.START)
            flow_child.set_valign(Gtk.Align.START)
            flow_child.set_hexpand(False)
            self.thumbnail_flow.append(flow_child)
            self.thumbnail_rows[page_index] = flow_child
            self.thumbnail_pictures[page_index] = placeholder
            self._thumbnail_queue.append(page_index)

        self._update_active_thumbnail(force=True)
        GLib.idle_add(lambda: self._generate_thumbnails(generation))

    def _generate_thumbnails(self, generation):
        if generation != self._thumbnail_generation:
            return False
        if self.document is None or self.file_path is None:
            return False
        # Render a few at a time so opening a long PDF stays responsive;
        # cached thumbnails make later opens instant.
        for _ in range(3):
            if not self._thumbnail_queue:
                return False
            page_index = self._thumbnail_queue.pop(0)
            thumbnail = ensure_page_thumbnail(self.file_path, page_index)
            if thumbnail is None:
                continue
            try:
                pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(
                    str(thumbnail), 82, 116, True
                )
            except Exception:
                continue
            placeholder = self.thumbnail_pictures.get(page_index)
            if placeholder is None:
                continue
            picture = Gtk.Picture.new_for_pixbuf(pixbuf)
            picture.set_content_fit(Gtk.ContentFit.CONTAIN)
            picture.set_can_shrink(True)
            picture.set_size_request(82, 116)
            parent = placeholder.get_parent()
            if parent is not None:
                parent.remove(placeholder)
                parent.prepend(picture)
                self.thumbnail_pictures[page_index] = picture
        if self._thumbnail_queue:
            GLib.idle_add(lambda: self._generate_thumbnails(generation))
        return False

    def _update_active_thumbnail(self, force=False):
        if not self.thumbnail_rows:
            return
        for page_index, row in self.thumbnail_rows.items():
            if page_index == self.page_index:
                row.add_css_class("rp-thumbnail-active")
            else:
                row.remove_css_class("rp-thumbnail-active")
        if force:
            GLib.idle_add(self._scroll_active_thumbnail_into_view)

    def _scroll_active_thumbnail_into_view(self):
        row = self.thumbnail_rows.get(self.page_index)
        if row is None or not hasattr(self, "thumbnail_scroll"):
            return False
        try:
            _ok, _x, y = row.translate_coordinates(self.thumbnail_flow, 0, 0)
        except Exception:
            return False
        adjustment = self.thumbnail_scroll.get_vadjustment()
        row_height = row.get_height() or 150
        view_top = adjustment.get_value()
        view_bottom = view_top + adjustment.get_page_size()
        if y < view_top:
            adjustment.set_value(max(adjustment.get_lower(), y - 8))
        elif y + row_height > view_bottom:
            adjustment.set_value(y + row_height - adjustment.get_page_size() + 8)
        return False

    # -- text selection ---------------------------------------------------------

    def _canvas_point_to_page(self, x, y):
        if self.document is None or not self.page_offsets:
            return None
        page_index = self._page_at_position(y)
        # If the point is in a gap, snap to the nearest page edge.
        if y < self.page_offsets[page_index]:
            if page_index > 0:
                previous_bottom = (
                    self.page_offsets[page_index - 1]
                    + self.page_rendered_heights[page_index - 1]
                )
                if y - previous_bottom < self.page_offsets[page_index] - y:
                    page_index -= 1
        page_width, page_height = self.page_sizes[page_index]
        scale = max(self.effective_zoom, 0.01)
        canvas_width = self.canvas.get_width() or self.scroller.get_width()
        origin_x = self._page_x(canvas_width, page_width, scale)
        pdf_x = _clamp((x - origin_x) / scale, 0.0, page_width)
        pdf_y = _clamp(
            (y - self.page_offsets[page_index]) / scale, 0.0, page_height
        )
        return (page_index, float(pdf_x), float(pdf_y))

    def _on_selection_drag_begin(self, _gesture, start_x, start_y):
        self._drag_start_point = (start_x, start_y)
        point = self._canvas_point_to_page(start_x, start_y)
        if point is None:
            return
        self.selection_start = point
        self.selection_end = point
        self.selection_style = Poppler.SelectionStyle.GLYPH
        self.selected_text = ""
        self._refresh_selection_controls()
        self.canvas.queue_draw()

    def _on_selection_drag_update(self, _gesture, offset_x, offset_y):
        if self._drag_start_point is None:
            return
        start_x, start_y = self._drag_start_point
        point = self._canvas_point_to_page(start_x + offset_x, start_y + offset_y)
        if point is None:
            return
        self.selection_end = point
        self._update_selected_text()
        self.canvas.queue_draw()

    def _on_selection_drag_end(self, _gesture, offset_x, offset_y):
        if self._drag_start_point is not None:
            start_x, start_y = self._drag_start_point
            point = self._canvas_point_to_page(
                start_x + offset_x, start_y + offset_y
            )
            if point is not None:
                self.selection_end = point
            if abs(offset_x) < 3 and abs(offset_y) < 3:
                self.clear_selection()
                self._drag_start_point = None
                return
        self._drag_start_point = None
        self._update_selected_text()
        if self.selected_text:
            self.status_label.set_label(
                f"SELECTED {len(self.selected_text)} CHARS"
            )
        self.canvas.queue_draw()

    def _on_canvas_click(self, _gesture, n_press, x, y):
        if n_press == 1:
            point = self._canvas_point_to_page(x, y)
            if point is not None:
                record = self._highlight_at_point(*point)
                if record is not None:
                    self._select_highlight(record["id"], jump=False)
            return
        if n_press not in (2, 3):
            return
        point = self._canvas_point_to_page(x, y)
        if point is None:
            return
        page_index, pdf_x, pdf_y = point
        self.selection_style = (
            Poppler.SelectionStyle.WORD
            if n_press == 2
            else Poppler.SelectionStyle.LINE
        )
        self.selection_start = (page_index, max(0.0, pdf_x - 1), max(0.0, pdf_y - 1))
        self.selection_end = (page_index, pdf_x + 1, pdf_y + 1)
        self._update_selected_text()
        if self.selected_text:
            self.status_label.set_label(
                f"SELECTED {len(self.selected_text)} CHARS"
            )
        self.canvas.queue_draw()

    def _selection_page_rect(self, page_index):
        if self.selection_start is None or self.selection_end is None:
            return None
        start_page, start_x, start_y = self.selection_start
        end_page, end_x, end_y = self.selection_end
        # Normalize into reading order.
        if (end_page, end_y, end_x) < (start_page, start_y, start_x):
            start_page, start_x, start_y, end_page, end_x, end_y = (
                end_page, end_x, end_y, start_page, start_x, start_y,
            )
        if page_index < start_page or page_index > end_page:
            return None
        page_width, page_height = self.page_sizes[page_index]
        if start_page == end_page:
            x1, x2 = sorted((start_x, end_x))
            y1, y2 = sorted((start_y, end_y))
            # Word/line clicks use a tiny rect; Poppler expands it.
            if self.selection_style != Poppler.SelectionStyle.GLYPH:
                x1, x2 = start_x, end_x
                y1, y2 = start_y, end_y
        elif page_index == start_page:
            x1, y1, x2, y2 = start_x, start_y, page_width, page_height
        elif page_index == end_page:
            x1, y1, x2, y2 = 0.0, 0.0, end_x, end_y
        else:
            x1, y1, x2, y2 = 0.0, 0.0, page_width, page_height
        rect = Poppler.Rectangle()
        rect.x1, rect.y1, rect.x2, rect.y2 = (
            float(x1), float(y1), float(x2), float(y2)
        )
        return rect

    def _update_selected_text(self):
        if self.document is None or self.selection_start is None:
            self.selected_text = ""
            self._refresh_selection_controls()
            return
        start_page = min(self.selection_start[0], self.selection_end[0])
        end_page = max(self.selection_start[0], self.selection_end[0])
        parts = []
        for page_index in range(start_page, end_page + 1):
            rect = self._selection_page_rect(page_index)
            if rect is None:
                continue
            try:
                text = self.document.get_page(page_index).get_selected_text(
                    self.selection_style, rect
                )
            except Exception:
                text = ""
            if text and text.strip():
                parts.append(text.strip())
        self.selected_text = "\n".join(parts)
        self._refresh_selection_controls()

    def _refresh_selection_controls(self):
        if not hasattr(self, "copy_selection_button"):
            return
        has_text = bool(self.selected_text)
        self.copy_selection_button.set_sensitive(has_text)
        if hasattr(self, "highlight_button"):
            self.highlight_button.set_sensitive(
                has_text or self.epub_book is not None
            )
        if has_text:
            self.selection_label.set_label(
                f"{len(self.selected_text)} characters selected · Ctrl+C copies"
            )
        else:
            self.selection_label.set_label(
                "Select text in the book, then Ctrl+H"
                if self.epub_book is not None
                else "Drag on a page to select text"
            )

    def clear_selection(self):
        self.selection_start = None
        self.selection_end = None
        self.selected_text = ""
        self.selection_style = Poppler.SelectionStyle.GLYPH
        self._refresh_selection_controls()
        if hasattr(self, "canvas"):
            self.canvas.queue_draw()

    def select_current_page_text(self):
        if self.document is None:
            return
        page_width, page_height = self.page_sizes[self.page_index]
        self.selection_style = Poppler.SelectionStyle.GLYPH
        self.selection_start = (self.page_index, 0.0, 0.0)
        self.selection_end = (self.page_index, page_width, page_height)
        self._update_selected_text()
        if self.selected_text:
            self.status_label.set_label(
                f"SELECTED {len(self.selected_text)} CHARS"
            )
        self.canvas.queue_draw()

    def copy_selected_text(self):
        if not self.selected_text:
            return False
        display = Gdk.Display.get_default()
        if display is None:
            return False
        clipboard = display.get_clipboard()
        clipboard.set_content(
            Gdk.ContentProvider.new_for_value(self.selected_text)
        )
        self.status_label.set_label("COPIED SELECTED TEXT")
        return True

    def _draw_selection_highlights(self, cr, page_index, origin_x, origin_y, scale, palette):
        rect = self._selection_page_rect(page_index)
        if rect is None or self.document is None:
            return
        try:
            regions = self.document.get_page(page_index).get_selection_region(
                1.0, self.selection_style, rect
            )
        except Exception:
            return
        fill = _hex_rgba(palette.get("primary", "#80d0df"), 0.45)
        cr.set_source_rgba(fill.red, fill.green, fill.blue, fill.alpha)
        for region in regions or []:
            x = origin_x + min(region.x1, region.x2) * scale
            y = origin_y + min(region.y1, region.y2) * scale
            width = max(1.0, abs(region.x2 - region.x1) * scale)
            height = max(1.0, abs(region.y2 - region.y1) * scale)
            cr.rectangle(x, y, width, height)
            cr.fill()

    # -- EPUB -----------------------------------------------------------------

    def _build_epub_viewer(self):
        self.epub_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, hexpand=True, vexpand=True,
            css_classes=["rp-viewer"],
        )
        self.epub_placeholder = Gtk.Label(
            label="EPUB reader needs webkitgtk-6.0 installed",
            halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER,
            hexpand=True, vexpand=True, css_classes=["rp-hint"],
        )
        self.epub_box.append(self.epub_placeholder)
        return self.epub_box

    def _ensure_webview(self):
        if self.webview is not None:
            return self.webview
        try:
            gi.require_version("WebKit", "6.0")
            from gi.repository import WebKit
        except Exception:
            return None
        self._webkit = WebKit
        self.webview = WebKit.WebView(hexpand=True, vexpand=True)
        settings = self.webview.get_settings()
        settings.set_enable_javascript(True)
        settings.set_enable_developer_extras(False)
        manager = self.webview.get_user_content_manager()
        manager.register_script_message_handler("ryopages", None)
        manager.connect(
            "script-message-received::ryopages",
            self._on_epub_script_message,
        )
        self.webview.connect("decide-policy", self._on_epub_policy)
        self.webview.connect("load-changed", self._on_epub_load_changed)
        self.epub_box.remove(self.epub_placeholder)
        self.epub_box.append(self.webview)
        return self.webview

    def _epub_css(self):
        palette = self.theme.palette
        return f"""
            html {{ background: {palette.get('background', '#111')} !important; }}
            body {{
                background: {palette.get('background', '#111')} !important;
                color: {palette.get('onSurface', '#eee')} !important;
                font-family: Geologica, sans-serif !important;
                font-size: {round(19 * self.epub_font_scale)}px !important;
                line-height: 1.65 !important;
                max-width: 42em !important;
                margin: 0 auto !important;
                padding: 2.2em 1.4em 4em !important;
            }}
            a {{ color: {palette.get('primary', '#80d0df')} !important; }}
            img, svg {{ max-width: 100% !important; height: auto !important; }}
            ::selection {{ background: {palette.get('primaryContainer', '#00454f')}; }}
        """

    def _apply_epub_style(self):
        if self.webview is None:
            return
        manager = self.webview.get_user_content_manager()
        manager.remove_all_style_sheets()
        sheet = self._webkit.UserStyleSheet.new(
            self._epub_css(),
            self._webkit.UserContentInjectedFrames.ALL_FRAMES,
            self._webkit.UserStyleLevel.USER,
            None,
            None,
        )
        manager.add_style_sheet(sheet)

    def open_epub(self, path):
        if self._ensure_webview() is None:
            self._show_error(
                "EPUB needs WebKitGTK",
                "Install webkitgtk-6.0 (sudo pacman -S webkitgtk-6.0), "
                "then reopen the book.",
            )
            self.status_label.set_label("EPUB NEEDS WEBKITGTK-6.0")
            return False
        self._save_position()
        try:
            book = EpubBook(path)
            extract_dir = book.extract()
        except Exception as error:
            self._show_error("Could not open EPUB", str(error))
            self.status_label.set_label("OPEN FAILED")
            return False
        existing = self.library.get(path)
        record = self.library.touch_opened(
            path, book.title, len(book.chapters)
        )
        self.document = None
        self.epub_book = book
        self.epub_extract_dir = extract_dir
        self.file_path = path
        self.document_title = book.title
        self.page_sizes = []
        self.page_offsets = []
        chapter = 0
        self._epub_resume_fraction = 0.0
        if existing is not None and record is not None:
            chapter = _clamp(
                int(record.get("last_page", 0) or 0), 0, len(book.chapters) - 1
            )
            self._epub_resume_fraction = _clamp(
                float(record.get("scroll_y", 0.0) or 0.0), 0.0, 1.0
            )
        self.outline_entries = [
            {
                "id": str(index),
                "title": entry["title"],
                "page": book.chapter_index_for_href(entry["href"]),
                "top": None,
                "left": None,
                "depth": entry.get("depth", 0),
                "has_children": False,
                "is_open": True,
                "href": entry["href"],
            }
            for index, entry in enumerate(book.toc)
        ]
        self.outline_collapsed = set()
        self.active_outline_id = None
        self._clear_search_state(clear_entry=True)
        self.clear_selection()
        self._stack.set_visible_child_name("epub")
        self.set_title(f"{path.name} — {APP_NAME}")
        self.path_label.set_label(path.name)
        self.status_label.set_label("RESUMED" if existing else "EPUB OPEN")
        self._refresh_document_labels()
        self._refresh_outline()
        self._refresh_thumbnails()
        self._load_highlights()
        self._refresh_library_views()
        self.goto_epub_chapter(chapter, resume=True)
        return True

    def goto_epub_chapter(self, index, fragment=None, resume=False):
        if self.epub_book is None or self.webview is None:
            return
        index = _clamp(int(index), 0, len(self.epub_book.chapters) - 1)
        self.page_index = index
        self._stack.set_visible_child_name("epub")
        chapter_file = self.epub_book.chapter_file(self.epub_extract_dir, index)
        uri = Gio.File.new_for_path(str(chapter_file)).get_uri()
        if fragment:
            uri = f"{uri}#{fragment}"
        self._epub_loading_resume = resume
        self._apply_epub_style()
        self.webview.load_uri(uri)
        self._refresh_controls()
        self._update_epub_outline_active()
        self._schedule_save_position()

    def _update_epub_outline_active(self):
        active_id = None
        for entry in self.outline_entries:
            if entry.get("page") is not None and entry["page"] <= self.page_index:
                active_id = entry["id"]
        self.active_outline_id = active_id
        for entry_id, row in self.outline_rows.items():
            if entry_id == active_id:
                row.add_css_class("rp-outline-active")
            else:
                row.remove_css_class("rp-outline-active")

    def _on_epub_load_changed(self, _webview, event):
        if event != self._webkit.LoadEvent.FINISHED:
            return
        self._apply_epub_style()
        self._apply_epub_highlights()
        if self.search_query and self.search_matches:
            chapter, occurrence = self.search_matches[self.search_index]
            if chapter == self.page_index:
                self._epub_find(self.search_query, occurrence)
        if getattr(self, "_epub_loading_resume", False):
            self._epub_loading_resume = False
            fraction = self._epub_resume_fraction
            if fraction > 0.01:
                self.webview.evaluate_javascript(
                    "window.scrollTo(0, document.body.scrollHeight * "
                    f"{fraction:.4f});",
                    -1, None, None, None, None, None,
                )
        self._refresh_controls()

    def _on_epub_policy(self, _webview, decision, decision_type):
        if decision_type != self._webkit.PolicyDecisionType.NAVIGATION_ACTION:
            return False
        action = decision.get_navigation_action()
        request = action.get_request()
        uri = request.get_uri() if request else ""
        if uri.startswith(("http://", "https://")):
            decision.ignore()
            Gio.AppInfo.launch_default_for_uri(uri, None)
            return True
        if uri.startswith("file://") and self.epub_book is not None:
            path = Gio.File.new_for_uri(uri).get_path()
            if path:
                try:
                    relative = Path(path).relative_to(self.epub_extract_dir)
                except ValueError:
                    return False
                # Chapter hrefs are relative to the OPF directory.
                href = str(relative)
                opf_dir = self.epub_book._opf_dir
                if opf_dir and href.startswith(opf_dir + "/"):
                    href = href[len(opf_dir) + 1:]
                index = self.epub_book.chapter_index_for_href(href)
                fragment = urlparse(uri).fragment or None
                if index is not None and index != self.page_index:
                    decision.ignore()
                    self.goto_epub_chapter(index, fragment=fragment)
                    return True
                if index is not None:
                    self.page_index = index
                    self._refresh_controls()
                    self._update_epub_outline_active()
                    self._schedule_save_position()
        return False

    def _epub_scroll_fraction(self, callback):
        if self.webview is None:
            callback(0.0)
            return

        def done(webview, result, _user_data=None):
            fraction = 0.0
            try:
                value = webview.evaluate_javascript_finish(result)
                fraction = float(value.to_double())
            except Exception:
                fraction = 0.0
            callback(_clamp(fraction, 0.0, 1.0))

        self.webview.evaluate_javascript(
            "(function(){var h=document.body.scrollHeight-window.innerHeight;"
            "return h>0 ? window.scrollY/h : 0;})()",
            -1, None, None, None, done, None,
        )

    def _save_epub_position(self):
        if self.epub_book is None or self.file_path is None:
            return
        chapter = self.page_index
        path = self.file_path
        title = self.document_title
        chapters = len(self.epub_book.chapters)

        def save(fraction):
            self.library.update_position(
                path,
                page=chapter,
                page_count=chapters,
                zoom_mode="manual",
                zoom=self.epub_font_scale,
                scroll_x=0.0,
                scroll_y=fraction,
            )

        self._epub_scroll_fraction(save)

    # -- EPUB search and highlights ------------------------------------------

    def _epub_find(self, query, occurrence=0):
        if self.webview is None or not query:
            return
        controller = self.webview.get_find_controller()
        options = (
            self._webkit.FindOptions.CASE_INSENSITIVE
            | self._webkit.FindOptions.WRAP_AROUND
        )
        controller.search(query, options, 1000)
        for _ in range(occurrence):
            controller.search_next()

    def _run_epub_search(self, query, jump=True):
        matches = []
        truncated = False
        needle = query.lower()
        for chapter in range(len(self.epub_book.chapters)):
            text = self.epub_book.chapter_text(chapter).lower()
            start = 0
            occurrence = 0
            while True:
                found = text.find(needle, start)
                if found < 0:
                    break
                matches.append((chapter, occurrence))
                occurrence += 1
                start = found + max(len(needle), 1)
                if len(matches) >= MAX_SEARCH_MATCHES:
                    truncated = True
                    break
            if truncated:
                break
        self.search_query = query
        self.search_matches = matches
        self.search_truncated = truncated
        if matches:
            self.search_index = next(
                (i for i, m in enumerate(matches) if m[0] >= self.page_index),
                0,
            )
            self.status_label.set_label(
                f"{len(matches)} MATCHES" + ("+" if truncated else "")
            )
            if jump:
                self._go_to_match(self.search_index)
            else:
                self._refresh_controls()
        else:
            self.search_index = -1
            self.status_label.set_label("NO MATCHES")
            self._refresh_controls()
        return False

    def create_epub_highlight(self):
        if self.epub_book is None or self.webview is None or not self.doc_key:
            return None
        script = """
        (function() {
          var sel = window.getSelection();
          if (!sel || sel.isCollapsed) return '';
          var text = sel.toString().trim();
          if (!text) return '';
          var range = sel.getRangeAt(0);
          var pre = document.createRange();
          pre.selectNodeContents(document.body);
          pre.setEnd(range.startContainer, range.startOffset);
          var prefix = pre.toString().slice(-60);
          var post = document.createRange();
          post.selectNodeContents(document.body);
          post.setStart(range.endContainer, range.endOffset);
          var suffix = post.toString().slice(0, 60);
          return JSON.stringify({text: text, prefix: prefix, suffix: suffix});
        })()
        """

        def done(webview, result, _user_data=None):
            payload = ""
            try:
                value = webview.evaluate_javascript_finish(result)
                payload = value.to_string() or ""
            except Exception:
                payload = ""
            if not payload:
                self.status_label.set_label("SELECT TEXT IN THE BOOK FIRST")
                return
            try:
                data = json.loads(payload)
            except Exception:
                return
            chapter = self.page_index
            anchor = {
                "type": "epub",
                "chapter": chapter,
                "href": self.epub_book.chapters[chapter]["href"],
                "quote": data.get("text", ""),
                "prefix": data.get("prefix", ""),
                "suffix": data.get("suffix", ""),
            }
            record = self.highlight_store.add(
                self.doc_key,
                chapter,
                [],
                data.get("text", ""),
                self.highlight_color,
                anchor=anchor,
            )
            self.highlights = self.highlight_store.for_document(self.doc_key)
            self.active_highlight_id = record["id"]
            self._refresh_highlights()
            self._apply_epub_highlights()
            self.status_label.set_label(
                f"HIGHLIGHTED · {len(self.highlights)} IN THIS BOOK"
            )

        self.webview.evaluate_javascript(
            script, -1, None, None, None, done, None
        )
        return None

    def _apply_epub_highlights(self):
        if self.epub_book is None or self.webview is None:
            return
        chapter_highlights = [
            {
                "id": record["id"],
                "quote": (record.get("anchor") or {}).get(
                    "quote", record.get("text", "")
                ),
                "color": HIGHLIGHT_COLORS.get(
                    record.get("color", DEFAULT_COLOR),
                    HIGHLIGHT_COLORS[DEFAULT_COLOR],
                ),
                "active": record["id"] == self.active_highlight_id,
            }
            for record in self.highlights
            if int(record.get("page", 0)) == self.page_index
            and (record.get("anchor") or {}).get("type") == "epub"
        ]
        script = """
        (function(highlights) {
          document.querySelectorAll('mark.rp-hl').forEach(function(m) {
            var parent = m.parentNode;
            while (m.firstChild) parent.insertBefore(m.firstChild, m);
            parent.removeChild(m);
            parent.normalize();
          });
          function norm(s) { return s.replace(/\\s+/g, ' '); }
          highlights.forEach(function(hl) {
            var quote = norm(hl.quote).trim();
            if (!quote) return;
            var walker = document.createTreeWalker(
              document.body, NodeFilter.SHOW_TEXT);
            var nodes = [], full = '', node;
            while ((node = walker.nextNode())) {
              if (node.parentElement &&
                  ['SCRIPT','STYLE'].includes(node.parentElement.tagName))
                continue;
              nodes.push({node: node, start: full.length});
              full += norm(node.textContent);
            }
            var at = full.indexOf(quote);
            if (at < 0) return;
            var end = at + quote.length;
            nodes.slice().reverse().forEach(function(entry) {
              var text = norm(entry.node.textContent);
              var nodeStart = entry.start, nodeEnd = entry.start + text.length;
              if (nodeEnd <= at || nodeStart >= end) return;
              var from = Math.max(at - nodeStart, 0);
              var to = Math.min(end - nodeStart, text.length);
              var range = document.createRange();
              range.setStart(entry.node, from);
              range.setEnd(entry.node, to);
              var mark = document.createElement('mark');
              mark.className = 'rp-hl';
              mark.dataset.highlightId = hl.id;
              mark.style.background = hl.color;
              mark.style.color = '#1a1a1a';
              mark.style.borderRadius = '2px';
              mark.style.cursor = 'pointer';
              if (hl.active) mark.style.outline = '2px solid ' + hl.color;
              try { range.surroundContents(mark); } catch (e) {}
            });
          });
          document.querySelectorAll('mark.rp-hl').forEach(function(m) {
            m.onclick = function() {
              if (window.webkit && window.webkit.messageHandlers.ryopages)
                window.webkit.messageHandlers.ryopages.postMessage(
                  m.dataset.highlightId);
            };
          });
          return document.querySelectorAll('mark.rp-hl').length;
        })(__HIGHLIGHTS__)
        """.replace("__HIGHLIGHTS__", json.dumps(chapter_highlights))
        self.webview.evaluate_javascript(
            script, -1, None, None, None, None, None
        )

    def _on_epub_script_message(self, _manager, message):
        try:
            highlight_id = message.to_string()
        except Exception:
            return
        if highlight_id:
            self._select_highlight(highlight_id, jump=False)

    # -- highlights -----------------------------------------------------------

    def _load_highlights(self):
        self.highlights = []
        self.active_highlight_id = None
        self.doc_key = None
        if self.file_path is not None and self.file_path.is_file():
            try:
                self.doc_key = document_key(self.file_path)
                self.highlight_store.register_document(
                    self.doc_key, self.file_path, self.document_title
                )
                self.highlights = self.highlight_store.for_document(self.doc_key)
            except Exception:
                self.doc_key = None
                self.highlights = []
        self._refresh_highlights()

    def _set_highlight_color(self, color_name):
        self.highlight_color = color_name
        for name, button in self.highlight_color_buttons.items():
            if name != color_name and button.get_active():
                button.set_active(False)
        # Recolour the active highlight too, when one is selected and
        # there is no fresh text selection waiting.
        if self.active_highlight_id and not self.selected_text:
            self.highlight_store.update(
                self.active_highlight_id, color=color_name
            )
            self.highlights = self.highlight_store.for_document(self.doc_key)
            self._refresh_highlights()
            if self.epub_book is not None:
                self._apply_epub_highlights()
            self.canvas.queue_draw()

    def create_highlight(self):
        if self.epub_book is not None:
            return self.create_epub_highlight()
        if (
            self.document is None
            or self.doc_key is None
            or not self.selected_text
            or self.selection_start is None
        ):
            return None
        start_page = min(self.selection_start[0], self.selection_end[0])
        end_page = max(self.selection_start[0], self.selection_end[0])
        page_rects = []
        for page_index in range(start_page, end_page + 1):
            rect = self._selection_page_rect(page_index)
            if rect is None:
                continue
            try:
                regions = self.document.get_page(
                    page_index
                ).get_selection_region(1.0, self.selection_style, rect)
            except Exception:
                regions = []
            rects = [
                [
                    round(min(r.x1, r.x2), 2),
                    round(min(r.y1, r.y2), 2),
                    round(max(r.x1, r.x2), 2),
                    round(max(r.y1, r.y2), 2),
                ]
                for r in regions or []
            ]
            if rects:
                page_rects.append({"page": page_index, "rects": rects})
        if not page_rects:
            return None
        record = self.highlight_store.add(
            self.doc_key,
            page_rects[0]["page"],
            page_rects,
            self.selected_text,
            self.highlight_color,
        )
        self.highlights = self.highlight_store.for_document(self.doc_key)
        self.active_highlight_id = record["id"]
        self.clear_selection()
        self._refresh_highlights()
        self.status_label.set_label(
            f"HIGHLIGHTED · {len(self.highlights)} IN THIS PDF"
        )
        self.canvas.queue_draw()
        return record

    def _refresh_highlights(self):
        if not hasattr(self, "highlight_list"):
            return
        self._clear_box(self.highlight_list)
        self.highlight_rows = {}
        has_highlights = bool(self.highlights)
        self.highlight_empty_label.set_visible(not has_highlights)
        for record in self.highlights:
            quote = " ".join((record.get("text") or "").split())
            if len(quote) > 90:
                quote = quote[:90].rstrip() + "…"
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            chip = Gtk.Label(
                label="■",
                css_classes=[
                    "rp-highlight-chip",
                    f"rp-highlight-{record.get('color', DEFAULT_COLOR)}",
                ],
            )
            row.append(chip)
            label = Gtk.Label(
                label=quote or "(highlight)",
                xalign=0,
                wrap=True,
                hexpand=True,
                css_classes=["rp-highlight-quote"],
            )
            row.append(label)
            row.append(Gtk.Label(
                label=(
                    f"ch. {int(record.get('page', 0)) + 1}"
                    if (record.get("anchor") or {}).get("type") == "epub"
                    else f"p. {int(record.get('page', 0)) + 1}"
                ),
                css_classes=["rp-recent-page"],
            ))
            button = Gtk.Button(css_classes=["rp-recent-row"])
            if record["id"] == self.active_highlight_id:
                button.add_css_class("rp-highlight-active")
            button.set_child(row)
            note = (record.get("note") or "").strip()
            button.set_tooltip_text(note or quote)
            button.connect(
                "clicked",
                lambda *_args, hid=record["id"]: self._select_highlight(
                    hid, jump=True
                ),
            )
            self.highlight_list.append(button)
            self.highlight_rows[record["id"]] = button

        active = self.highlight_store.get(self.active_highlight_id) \
            if self.active_highlight_id else None
        has_active = active is not None
        self.highlight_note_entry.set_sensitive(has_active)
        self.highlight_note_button.set_sensitive(has_active)
        self.highlight_delete_button.set_sensitive(has_active)
        self.highlight_send_button.set_sensitive(has_active)
        self.highlight_export_button.set_sensitive(has_highlights)
        if has_active:
            if self.highlight_note_entry.get_text() != (active.get("note") or ""):
                self.highlight_note_entry.set_text(active.get("note") or "")
        else:
            self.highlight_note_entry.set_text("")

    def _select_highlight(self, highlight_id, jump=False):
        record = self.highlight_store.get(highlight_id)
        if record is None:
            return
        self.active_highlight_id = highlight_id
        self._refresh_highlights()
        if jump:
            self.set_page(int(record.get("page", 0)))
        if self.epub_book is not None:
            self._apply_epub_highlights()
        self.canvas.queue_draw()

    def save_highlight_note(self):
        if not self.active_highlight_id:
            return
        self.highlight_store.update(
            self.active_highlight_id,
            note=self.highlight_note_entry.get_text().strip(),
        )
        self.highlights = self.highlight_store.for_document(self.doc_key)
        self._refresh_highlights()
        self.status_label.set_label("HIGHLIGHT NOTE SAVED")

    def delete_active_highlight(self):
        if not self.active_highlight_id:
            return
        if self.highlight_store.delete(self.active_highlight_id):
            self.active_highlight_id = None
            self.highlights = self.highlight_store.for_document(self.doc_key)
            self._refresh_highlights()
            self.status_label.set_label("HIGHLIGHT DELETED")
            if self.epub_book is not None:
                self._apply_epub_highlights()
            self.canvas.queue_draw()

    def export_highlights(self, active_only=False):
        if self.doc_key is None or not self.highlights:
            return None
        include_ids = None
        if active_only:
            if not self.active_highlight_id:
                return None
            include_ids = {self.active_highlight_id}
        try:
            note_path = export_to_ryonotes(
                self.highlight_store,
                self.doc_key,
                self.document_title,
                self.file_path,
                include_ids=include_ids,
            )
        except Exception as error:
            self._show_error("Could not export to Ryonotes", str(error))
            return None
        self.status_label.set_label("EXPORTED TO RYONOTES")
        return note_path

    def _highlight_at_point(self, page_index, pdf_x, pdf_y):
        for record in reversed(self.highlights):
            for entry in record.get("page_rects", []):
                if entry.get("page") != page_index:
                    continue
                for x1, y1, x2, y2 in entry.get("rects", []):
                    if x1 <= pdf_x <= x2 and y1 <= pdf_y <= y2:
                        return record
        return None

    def _draw_saved_highlights(self, context, page_index):
        for record in self.highlights:
            colour = _hex_rgba(
                HIGHLIGHT_COLORS.get(
                    record.get("color", DEFAULT_COLOR),
                    HIGHLIGHT_COLORS[DEFAULT_COLOR],
                ),
                0.42,
            )
            context.set_source_rgba(
                colour.red, colour.green, colour.blue, colour.alpha
            )
            for entry in record.get("page_rects", []):
                if entry.get("page") != page_index:
                    continue
                for x1, y1, x2, y2 in entry.get("rects", []):
                    context.rectangle(x1, y1, max(1.0, x2 - x1), max(1.0, y2 - y1))
                    context.fill()
            if record["id"] == self.active_highlight_id:
                outline = _hex_rgba(
                    HIGHLIGHT_COLORS.get(
                        record.get("color", DEFAULT_COLOR),
                        HIGHLIGHT_COLORS[DEFAULT_COLOR],
                    ),
                    0.95,
                )
                context.set_source_rgba(
                    outline.red, outline.green, outline.blue, outline.alpha
                )
                context.set_line_width(1.4)
                for entry in record.get("page_rects", []):
                    if entry.get("page") != page_index:
                        continue
                    for x1, y1, x2, y2 in entry.get("rects", []):
                        context.rectangle(x1, y1, x2 - x1, y2 - y1)
                        context.stroke()

    # -- search -------------------------------------------------------------

    def focus_search(self):
        if not self._sidebar_scroll.get_visible():
            self._sidebar_scroll.set_visible(True)
        if self.document is not None:
            self._stack.set_visible_child_name("viewer")
        elif self.epub_book is not None:
            self._stack.set_visible_child_name("epub")
        self.search_entry.grab_focus()
        self.search_entry.select_region(0, -1)

    def _on_search_changed(self, entry):
        if self._search_timer is not None:
            GLib.source_remove(self._search_timer)
        query = entry.get_text()
        if not query.strip():
            self._clear_search_state(clear_entry=False)
            self._refresh_controls()
            self.canvas.queue_draw()
            return
        self._search_timer = GLib.timeout_add(
            300, lambda: self._run_search(query, jump=True)
        )

    def _on_search_activate(self, entry):
        query = entry.get_text().strip()
        if query and query != self.search_query:
            self._run_search(query, jump=True)
        elif self.search_matches:
            self.next_match()

    def _on_search_key_pressed(self, _controller, keyval, _keycode, state):
        key = (Gdk.keyval_name(keyval) or "").lower()
        if key in {"return", "kp_enter"} and (state & Gdk.ModifierType.SHIFT_MASK):
            self.previous_match()
            return True
        if key == "escape":
            self.clear_search()
            return True
        return False

    def _run_search(self, query, jump=True):
        self._search_timer = None
        query = query.strip()
        if not query:
            self._clear_search_state(clear_entry=False)
            self._refresh_controls()
            return False
        if self.epub_book is not None:
            return self._run_epub_search(query, jump=jump)
        if self.document is None:
            self.status_label.set_label("OPEN A BOOK TO SEARCH")
            self.search_result_label.set_label("No document")
            return False

        matches = []
        truncated = False
        for page_index in range(self.page_count()):
            page = self.document.get_page(page_index)
            for rect in page.find_text(query):
                matches.append(
                    (page_index, float(rect.x1), float(rect.y1),
                     float(rect.x2), float(rect.y2))
                )
                if len(matches) >= MAX_SEARCH_MATCHES:
                    truncated = True
                    break
            if truncated:
                break

        self.search_query = query
        self.search_matches = matches
        self.search_truncated = truncated
        if matches:
            self.search_index = next(
                (i for i, match in enumerate(matches) if match[0] >= self.page_index),
                0,
            )
            self.status_label.set_label(
                f"{len(matches)} MATCHES" + ("+" if truncated else "")
            )
            if jump:
                self._go_to_match(self.search_index)
            else:
                self._refresh_controls()
                self.canvas.queue_draw()
        else:
            self.search_index = -1
            self.status_label.set_label("NO MATCHES")
            self._refresh_controls()
            self.canvas.queue_draw()
        return False

    def _refresh_search_controls(self):
        if not hasattr(self, "search_result_label"):
            return
        has_matches = bool(self.search_matches)
        self.search_prev_button.set_sensitive(has_matches)
        self.search_next_button.set_sensitive(has_matches)
        self.search_clear_button.set_sensitive(bool(self.search_query))
        if has_matches:
            suffix = "+" if self.search_truncated else ""
            self.search_result_label.set_label(
                f"{self.search_index + 1} / {len(self.search_matches)}{suffix}"
            )
        elif self.search_query:
            self.search_result_label.set_label("0 matches")
        else:
            self.search_result_label.set_label("No search")

    def _clear_search_state(self, clear_entry=False):
        self.search_query = ""
        self.search_matches = []
        self.search_index = -1
        self.search_truncated = False
        if clear_entry and hasattr(self, "search_entry"):
            self.search_entry.set_text("")

    def clear_search(self):
        self._clear_search_state(clear_entry=True)
        if self.epub_book is not None and self.webview is not None:
            self.webview.get_find_controller().search_finish()
        self.status_label.set_label("SEARCH CLEARED" if self.document else "LIBRARY")
        self._refresh_controls()
        if hasattr(self, "canvas"):
            self.canvas.queue_draw()

    def next_match(self):
        if not self.search_matches:
            query = self.search_entry.get_text().strip()
            if query:
                self._run_search(query, jump=True)
            return
        self._go_to_match((self.search_index + 1) % len(self.search_matches))

    def previous_match(self):
        if not self.search_matches:
            query = self.search_entry.get_text().strip()
            if query:
                self._run_search(query, jump=True)
            return
        self._go_to_match((self.search_index - 1) % len(self.search_matches))

    def _go_to_match(self, index):
        if not self.search_matches:
            return
        self.search_index = index % len(self.search_matches)
        match = self.search_matches[self.search_index]
        if self.epub_book is not None:
            chapter, occurrence = match
            if chapter != self.page_index:
                self.goto_epub_chapter(chapter)
            else:
                self._epub_find(self.search_query, occurrence)
            self._refresh_controls()
            return
        self.page_index = match[0]
        GLib.timeout_add(40, lambda: self._scroll_to_match(match))
        self._refresh_controls()
        self.canvas.queue_draw()

    def _page_x(self, canvas_width, page_width, scale):
        rendered_width = page_width * scale
        return max((canvas_width - rendered_width) / 2, PAGE_PADDING / 2)

    def _scroll_to_match(self, match):
        if self.document is None or not self.page_offsets:
            return False
        self._update_canvas_size()
        page_index, x1, _y1, _x2, y2 = match
        page_width, page_height = self.page_sizes[page_index]
        scale = self.effective_zoom
        canvas_width = self.canvas.get_width() or self.scroller.get_width()
        origin_x = self._page_x(canvas_width, page_width, scale)
        origin_y = self.page_offsets[page_index]
        # Poppler rectangles use PDF coordinates: origin at bottom-left.
        rect_top = page_height - y2
        target_x = origin_x + x1 * scale - self.scroller.get_width() * 0.25
        target_y = origin_y + rect_top * scale - self.scroller.get_height() * 0.35
        self._scroll_to(target_x=target_x, target_y=target_y)
        self._schedule_save_position()
        return False

    # -- rendering ----------------------------------------------------------

    def _queue_redraw(self):
        if hasattr(self, "canvas"):
            self.canvas.queue_draw()

    def _render_page_surface(self, page_index, scale):
        """Render a page offscreen at the origin and cache the surface.

        Rendering Poppler text directly at a large document y-offset can
        garble glyphs in the GTK/Cairo pipeline; painting a cached page
        surface into the continuous strip avoids that and makes scrolling
        cheaper.
        """
        device_scale = 1
        if hasattr(self, "canvas"):
            try:
                device_scale = max(1, int(self.canvas.get_scale_factor()))
            except Exception:
                device_scale = 1
        selection_rect = self._selection_page_rect(page_index)
        overlay_key = (
            tuple(
                match for match in self.search_matches if match[0] == page_index
            ),
            self.search_index,
            None
            if selection_rect is None
            else (
                round(selection_rect.x1, 2),
                round(selection_rect.y1, 2),
                round(selection_rect.x2, 2),
                round(selection_rect.y2, 2),
                int(self.selection_style),
            ),
            self.theme.palette.get("primary"),
            tuple(
                (
                    record["id"],
                    record.get("color"),
                    record["id"] == self.active_highlight_id,
                )
                for record in self.highlights
                if any(
                    entry.get("page") == page_index
                    for entry in record.get("page_rects", [])
                )
            ),
        )
        key = (page_index, round(scale, 4), device_scale, overlay_key)
        cached = self._page_surface_cache.get(key)
        if cached is not None:
            self._page_surface_cache.move_to_end(key)
            return cached

        page_width, page_height = self.page_sizes[page_index]
        pixel_scale = scale * device_scale
        width = max(1, int(math.ceil(page_width * pixel_scale)))
        height = max(1, int(math.ceil(page_height * pixel_scale)))
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, height)
        if device_scale != 1:
            surface.set_device_scale(device_scale, device_scale)
        context = cairo.Context(surface)
        context.set_source_rgb(1, 1, 1)
        context.paint()
        # The surface device scale already maps logical units to device
        # pixels; scaling the context by pixel_scale as well would render
        # the page device_scale times too large and clip it.
        context.scale(scale, scale)
        self.document.get_page(page_index).render(context)
        # Bake search/selection highlights into the page surface at the
        # origin; drawing them later at large document y-offsets can be
        # clipped by the GTK/Cairo pipeline, like the glyph garbling was.
        self._draw_saved_highlights(context, page_index)
        self._draw_search_highlights(
            context, page_index, 0, 0, 1.0, page_height, self.theme.palette
        )
        self._draw_selection_highlights(
            context, page_index, 0, 0, 1.0, self.theme.palette
        )
        surface.flush()

        self._page_surface_cache[key] = surface
        pixels = width * height
        max_cached = 8 if pixels < 2_000_000 else 4 if pixels < 6_000_000 else 2
        while len(self._page_surface_cache) > max_cached:
            self._page_surface_cache.popitem(last=False)
        return surface

    def _draw_page(self, _area, cr, width, height):
        """Draw only the pages intersecting the visible clip (virtualized)."""
        if self.document is None or not self.page_offsets:
            return
        if abs(height - self.document_height) > 2:
            GLib.idle_add(self._update_canvas_size)
        scale = self.effective_zoom
        palette = self.theme.palette
        try:
            _clip_x1, clip_y1, _clip_x2, clip_y2 = cr.clip_extents()
        except Exception:
            clip_y1, clip_y2 = 0, height

        for page_index, (page_width, page_height) in enumerate(self.page_sizes):
            y = self.page_offsets[page_index]
            rendered_width = page_width * scale
            rendered_height = page_height * scale
            if y + rendered_height < clip_y1 - PAGE_GAP:
                continue
            if y > clip_y2 + PAGE_GAP:
                break
            x = int(round(self._page_x(width, page_width, scale)))
            y = int(round(y))

            shadow = _hex_rgba("#000000", 0.38)
            cr.set_source_rgba(shadow.red, shadow.green, shadow.blue, shadow.alpha)
            _rounded_rect(cr, x + 7, y + 10, rendered_width, rendered_height, 3)
            cr.fill()

            cr.set_source_rgb(1, 1, 1)
            _rounded_rect(cr, x, y, rendered_width, rendered_height, 2)
            cr.fill()

            cr.save()
            _rounded_rect(cr, x, y, rendered_width, rendered_height, 2)
            cr.clip()
            cr.set_source_surface(
                self._render_page_surface(page_index, scale), x, y
            )
            cr.paint()
            cr.restore()

            border = _hex_rgba(palette.get("outlineVariant", "#394244"), 0.9)
            cr.set_source_rgba(border.red, border.green, border.blue, border.alpha)
            cr.set_line_width(1)
            _rounded_rect(
                cr, x + 0.5, y + 0.5, rendered_width - 1, rendered_height - 1, 2
            )
            cr.stroke()

            label = _hex_rgba(palette.get("outline", "#7d9296"), 0.95)
            cr.set_source_rgba(label.red, label.green, label.blue, label.alpha)
            cr.select_font_face("monospace")
            cr.set_font_size(11)
            text = f"{page_index + 1} / {len(self.page_sizes)}"
            extents = cr.text_extents(text)
            cr.move_to(
                x + rendered_width - extents.width,
                y + rendered_height + 19,
            )
            cr.show_text(text)

    def _draw_search_highlights(
        self, cr, page_index, origin_x, origin_y, scale, page_height, palette
    ):
        if not self.search_matches:
            return
        fill = _hex_rgba(palette.get("primary", "#80d0df"), 0.42)
        current_fill = _hex_rgba(palette.get("primary", "#80d0df"), 0.62)
        outline = _hex_rgba(palette.get("onPrimary", "#002c33"), 0.92)
        for index, match in enumerate(self.search_matches):
            match_page, x1, y1, x2, y2 = match
            if match_page != page_index:
                continue
            rect_x = origin_x + min(x1, x2) * scale
            rect_y = origin_y + (page_height - max(y1, y2)) * scale
            rect_w = max(2.0, abs(x2 - x1) * scale)
            rect_h = max(2.0, abs(y2 - y1) * scale)
            colour = current_fill if index == self.search_index else fill
            cr.set_source_rgba(colour.red, colour.green, colour.blue, colour.alpha)
            _rounded_rect(cr, rect_x - 1, rect_y - 1, rect_w + 2, rect_h + 2, 2)
            cr.fill()
            if index == self.search_index:
                cr.set_source_rgba(outline.red, outline.green, outline.blue, outline.alpha)
                cr.set_line_width(2)
                _rounded_rect(cr, rect_x - 1, rect_y - 1, rect_w + 2, rect_h + 2, 2)
                cr.stroke()

    # -- input --------------------------------------------------------------

    def toggle_sidebar(self):
        self._sidebar_scroll.set_visible(not self._sidebar_scroll.get_visible())
        GLib.idle_add(self._update_canvas_size)

    def _install_drop_target(self):
        drop_target = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        drop_target.connect("drop", self._on_drop)
        self.add_controller(drop_target)

    def _on_drop(self, _target, value, _x, _y):
        try:
            files = value.get_files()
        except Exception:
            return False
        for gfile in files:
            path = gfile.get_path()
            if path and path.lower().endswith((".pdf", ".epub")):
                return self.open_gfile(gfile)
        self.status_label.set_label("DROP A PDF OR EPUB")
        return False

    def _install_keyboard(self):
        controller = Gtk.EventControllerKey.new()
        controller.connect("key-pressed", self._on_key_pressed)
        self.add_controller(controller)

    def _on_key_pressed(self, _controller, keyval, _keycode, state):
        key = (Gdk.keyval_name(keyval) or "").lower()
        control = bool(state & Gdk.ModifierType.CONTROL_MASK)
        shift = bool(state & Gdk.ModifierType.SHIFT_MASK)
        focus = self.get_focus()
        editing = isinstance(focus, (Gtk.Entry, Gtk.Text, Gtk.SearchEntry))

        if control and key == "o":
            self.open_dialog()
            return True
        if control and key == "f":
            self.focus_search()
            return True
        if control and key == "c" and not editing and self.selected_text:
            self.copy_selected_text()
            return True
        if control and key == "a" and not editing:
            self.select_current_page_text()
            return True
        if control and key == "h" and not editing and (
            self.selected_text or self.epub_book is not None
        ):
            self.create_highlight()
            return True
        if control and key == "q":
            self.close()
            return True
        if control and key == "backslash":
            self.toggle_sidebar()
            return True
        if key == "f3":
            self.previous_match() if shift else self.next_match()
            return True
        if editing:
            return False
        if key == "delete" and self.active_highlight_id:
            self.delete_active_highlight()
            return True
        if key == "escape":
            if self.selected_text or self.selection_start is not None:
                self.clear_selection()
            elif self.search_query:
                self.clear_search()
            else:
                self.show_shelf()
            return True
        if control and key in {"plus", "equal", "kp_add"}:
            self.zoom_in()
            return True
        if control and key in {"minus", "kp_subtract"}:
            self.zoom_out()
            return True
        if control and key in {"0", "kp_0"}:
            self.set_zoom(1.0)
            return True
        if key in {"right", "page_down", "down"}:
            self.next_page()
            return True
        if key in {"left", "page_up", "up"}:
            self.previous_page()
            return True
        if key == "space":
            self.previous_page() if shift else self.next_page()
            return True
        if key == "home":
            self.set_page(0)
            return True
        if key == "end":
            self.set_page(self.page_count() - 1)
            return True
        if key == "f":
            self.set_zoom_mode("fit-width")
            return True
        return False

    def _on_scroll(self, controller, _dx, dy):
        state = controller.get_current_event_state()
        if not (state & Gdk.ModifierType.CONTROL_MASK):
            return False
        if dy < 0:
            self.zoom_in()
        elif dy > 0:
            self.zoom_out()
        return True

    def _on_close_request(self, *_args):
        self._save_position()
        self._state.update(
            {
                "window_width": self.get_width(),
                "window_height": self.get_height(),
                "sidebar": self._sidebar_scroll.get_visible(),
                "zoom_mode": self.zoom_mode,
                "zoom": self.zoom,
                "epub_font_scale": self.epub_font_scale,
            }
        )
        save_state(self._state)
        return False


class RyopagesApplication(Adw.Application):
    def __init__(self):
        super().__init__(
            application_id=APP_ID,
            flags=Gio.ApplicationFlags.HANDLES_OPEN,
        )
        self.window = None

    def _ensure_window(self):
        if self.window is None:
            self.window = RyopagesWindow(self)
        return self.window

    def do_activate(self):
        window = self._ensure_window()
        window.present()

    def do_open(self, files, _n_files, _hint):
        window = self._ensure_window()
        if files:
            window.open_gfile(files[0])
        window.present()


def main():
    app = RyopagesApplication()
    return app.run(sys.argv)
