"""Ryopages: a lithic, Ryoku-native PDF reader.

Phase 0 proves the core loop: open a PDF from anywhere, render it natively
with Poppler, move between pages, and zoom — all wearing Ryoku's live matugen
palette.  Library/recents, search and annotations arrive in later phases.
"""

import math
import sys
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("Poppler", "0.18")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango, Poppler

from .state import load_state, save_state
from .theme import ThemeWatcher

APP_ID = "dev.ryoku.ryopages"
APP_NAME = "Ryopages"
PAGE_PADDING = 64
MIN_ZOOM = 0.25
MAX_ZOOM = 4.0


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
        self._stack.add_named(self._build_empty_state(), "empty")
        self._stack.add_named(self._build_viewer(), "viewer")
        self._stack.set_visible_child_name("empty")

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

        box.append(self._section("02", "NAVIGATE", "頁"))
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

        box.append(self._section("03", "VIEW", "見"))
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
        box.append(Gtk.Label(
            label="Ctrl + scroll zooms. Drag a PDF anywhere onto the window to open it.",
            xalign=0,
            wrap=True,
            css_classes=["rp-hint"],
        ))

        spacer = Gtk.Box(vexpand=True)
        box.append(spacer)
        box.append(Gtk.Label(
            label="PDF ONLY · PHASE 0",
            xalign=0,
            css_classes=["rp-hint", "rp-mono"],
        ))
        return box

    def _build_empty_state(self):
        box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=14,
            halign=Gtk.Align.CENTER,
            valign=Gtk.Align.CENTER,
            hexpand=True,
            vexpand=True,
        )
        box.append(Gtk.Label(label="頁", css_classes=["rp-empty-mark"]))
        box.append(Gtk.Label(label="RYOPAGES", css_classes=["rp-empty-title"]))
        box.append(Gtk.Label(
            label="Open a PDF from anywhere. No library folder required.",
            css_classes=["rp-empty-sub"],
        ))
        open_button = Gtk.Button(label="OPEN PDF", css_classes=["rp-button"])
        open_button.set_halign(Gtk.Align.CENTER)
        open_button.connect("clicked", lambda *_: self.open_dialog())
        box.append(open_button)
        box.append(Gtk.Label(
            label="CTRL+O  ·  DRAG & DROP  ·  RYOPAGES FILE.PDF",
            css_classes=["rp-empty-hint"],
        ))
        return box

    def _build_viewer(self):
        self.canvas = Gtk.DrawingArea(
            hexpand=True,
            vexpand=True,
            css_classes=["rp-canvas"],
        )
        self.canvas.set_draw_func(self._draw_page)
        self.canvas.connect("resize", self._on_canvas_resize)

        self.scroller = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.AUTOMATIC,
            vscrollbar_policy=Gtk.PolicyType.AUTOMATIC,
            hexpand=True,
            vexpand=True,
            css_classes=["rp-viewer"],
        )
        self.scroller.set_child(self.canvas)

        scroll_controller = Gtk.EventControllerScroll.new(
            Gtk.EventControllerScrollFlags.VERTICAL
        )
        scroll_controller.connect("scroll", self._on_scroll)
        self.scroller.add_controller(scroll_controller)
        return self.scroller

    def _build_footer(self):
        footer = Gtk.CenterBox(css_classes=["rp-footer"])
        self.status_label = Gtk.Label(label="READY", xalign=0)
        footer.set_start_widget(self.status_label)
        self.footer_page_label = Gtk.Label(label="NO DOCUMENT")
        footer.set_center_widget(self.footer_page_label)
        footer.set_end_widget(Gtk.Label(label="頁  |||||  RYOPAGES"))
        return footer

    # -- opening documents ----------------------------------------------

    def open_dialog(self):
        dialog = Gtk.FileDialog(title="Open PDF", modal=True)
        pdf_filter = Gtk.FileFilter(name="PDF documents")
        pdf_filter.add_mime_type("application/pdf")
        pdf_filter.add_pattern("*.pdf")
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
        self.open_gfile(Gio.File.new_for_path(str(Path(path).expanduser())))

    def open_gfile(self, gfile):
        path_value = gfile.get_path()
        path = Path(path_value) if path_value else None
        try:
            document = Poppler.Document.new_from_gfile(gfile, None, None)
            page_count = document.get_n_pages()
            if page_count <= 0:
                raise GLib.Error("This PDF has no pages.")
        except Exception as error:
            self._show_error("Could not open PDF", str(error))
            self.status_label.set_label("OPEN FAILED")
            return False

        self.document = document
        self.file_path = path
        metadata_title = (document.get_title() or "").strip()
        self.document_title = metadata_title or (path.stem if path else "Untitled PDF")
        self.page_index = 0
        self._stack.set_visible_child_name("viewer")
        self.set_title(f"{path.name if path else self.document_title} — {APP_NAME}")
        self.path_label.set_label(path.name if path else self.document_title)
        self.status_label.set_label("PDF OPEN")
        self._refresh_document_labels()
        self._refresh_controls()
        GLib.idle_add(self._after_open)
        return True

    def _after_open(self):
        self._update_canvas_size()
        self._reset_scroll()
        self.canvas.queue_draw()
        return False

    def _refresh_document_labels(self):
        if self.document is None:
            self.doc_title_label.set_label("No PDF open")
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

    # -- page and zoom controls -----------------------------------------

    def page_count(self):
        return self.document.get_n_pages() if self.document is not None else 0

    def set_page(self, index):
        if self.document is None:
            return
        self.page_index = _clamp(int(index), 0, self.page_count() - 1)
        self._update_canvas_size()
        self._reset_scroll()
        self._refresh_controls()
        self.canvas.queue_draw()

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

    def set_zoom_mode(self, mode):
        self.zoom_mode = mode
        self._update_canvas_size()
        self._refresh_controls()
        self.canvas.queue_draw()

    def set_zoom(self, value):
        self.zoom_mode = "manual"
        self.zoom = _clamp(float(value), MIN_ZOOM, MAX_ZOOM)
        self.effective_zoom = self.zoom
        self._update_canvas_size()
        self._refresh_controls()
        self.canvas.queue_draw()

    def zoom_in(self):
        self.set_zoom(self.effective_zoom * 1.2)

    def zoom_out(self):
        self.set_zoom(self.effective_zoom / 1.2)

    def _current_page_size(self):
        if self.document is None:
            return (612.0, 792.0)
        page = self.document.get_page(self.page_index)
        width, height = page.get_size()
        return (max(width, 1.0), max(height, 1.0))

    def _update_canvas_size(self):
        if not hasattr(self, "canvas"):
            return False
        if self.document is None:
            self.canvas.set_content_width(0)
            self.canvas.set_content_height(0)
            return False

        page_width, page_height = self._current_page_size()
        viewport_width = self.scroller.get_width() or self.canvas.get_width()
        viewport_height = self.scroller.get_height() or self.canvas.get_height()

        if self.zoom_mode == "fit-width":
            self.canvas.set_content_width(0)
            if viewport_width > PAGE_PADDING + 40:
                self.effective_zoom = _clamp(
                    (viewport_width - PAGE_PADDING) / page_width,
                    MIN_ZOOM,
                    MAX_ZOOM,
                )
                self.canvas.set_content_height(
                    int(math.ceil(page_height * self.effective_zoom + PAGE_PADDING))
                )
        elif self.zoom_mode == "fit-page":
            self.canvas.set_content_width(0)
            self.canvas.set_content_height(0)
            if viewport_width > PAGE_PADDING and viewport_height > PAGE_PADDING:
                self.effective_zoom = _clamp(
                    min(
                        (viewport_width - PAGE_PADDING) / page_width,
                        (viewport_height - PAGE_PADDING) / page_height,
                    ),
                    MIN_ZOOM,
                    MAX_ZOOM,
                )
        else:
            self.effective_zoom = self.zoom
            self.canvas.set_content_width(
                int(math.ceil(page_width * self.zoom + PAGE_PADDING))
            )
            self.canvas.set_content_height(
                int(math.ceil(page_height * self.zoom + PAGE_PADDING))
            )
        self._refresh_zoom_label()
        return False

    def _on_canvas_resize(self, _area, width, _height):
        if self.document is None or self.zoom_mode != "fit-width":
            return
        if width > 100 and abs(width - self._last_canvas_width) > 2:
            self._last_canvas_width = width
            GLib.idle_add(self._update_canvas_size)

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
            has_document = self.document is not None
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
            if has_document:
                self.footer_page_label.set_label(
                    f"PAGE {self.page_index + 1} / {self.page_count()}  ·  "
                    f"{round(self.effective_zoom * 100)}%"
                )
            else:
                self.footer_page_label.set_label("NO DOCUMENT")
        finally:
            self._updating_controls = False

    # -- rendering --------------------------------------------------------

    def _queue_redraw(self):
        if hasattr(self, "canvas"):
            self.canvas.queue_draw()

    def _draw_page(self, _area, cr, width, height):
        if self.document is None:
            return
        page = self.document.get_page(self.page_index)
        page_width, page_height = page.get_size()
        page_width = max(page_width, 1.0)
        page_height = max(page_height, 1.0)

        if self.zoom_mode == "fit-width":
            scale = _clamp((width - PAGE_PADDING) / page_width, MIN_ZOOM, MAX_ZOOM)
        elif self.zoom_mode == "fit-page":
            scale = _clamp(
                min(
                    (width - PAGE_PADDING) / page_width,
                    (height - PAGE_PADDING) / page_height,
                ),
                MIN_ZOOM,
                MAX_ZOOM,
            )
        else:
            scale = self.zoom

        if abs(scale - self.effective_zoom) > 0.001:
            self.effective_zoom = scale
            GLib.idle_add(self._refresh_controls)

        rendered_width = page_width * scale
        rendered_height = page_height * scale
        x = max((width - rendered_width) / 2, PAGE_PADDING / 2)
        if rendered_height + PAGE_PADDING <= height:
            y = (height - rendered_height) / 2
        else:
            y = PAGE_PADDING / 2

        palette = self.theme.palette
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
        cr.translate(x, y)
        cr.scale(scale, scale)
        page.render(cr)
        cr.restore()

        border = _hex_rgba(palette.get("outlineVariant", "#394244"), 0.9)
        cr.set_source_rgba(border.red, border.green, border.blue, border.alpha)
        cr.set_line_width(1)
        _rounded_rect(cr, x + 0.5, y + 0.5, rendered_width - 1, rendered_height - 1, 2)
        cr.stroke()

    # -- input ------------------------------------------------------------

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
            if path and path.lower().endswith(".pdf"):
                return self.open_gfile(gfile)
        self.status_label.set_label("DROP A PDF")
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
        editing = isinstance(focus, (Gtk.Entry, Gtk.Text))

        if control and key == "o":
            self.open_dialog()
            return True
        if control and key == "q":
            self.close()
            return True
        if control and key == "backslash":
            self.toggle_sidebar()
            return True
        if editing:
            return False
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
        self._state.update(
            {
                "window_width": self.get_width(),
                "window_height": self.get_height(),
                "sidebar": self._sidebar_scroll.get_visible(),
                "zoom_mode": self.zoom_mode,
                "zoom": self.zoom,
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
