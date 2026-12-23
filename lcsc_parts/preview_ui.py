"""wxPython 2D preview dialog (symbol and footprint) for LCSC parts."""
from __future__ import annotations

import math
import traceback

import wx

from . import PLUGIN_NAME
from .bootstrap import log_crash
from .preview import (
    CircleItem,
    LineItem,
    PartPreview,
    PolyItem,
    Scene,
    TextItem,
)

NAVY = "#0F172A"
ACCENT = "#14B8A6"
BODY_BG = "#F3F5FA"
TEXT_BODY = "#334155"
TEXT_MUTED = "#64748B"
WARN = "#B45309"


def _colour(hex_string: str) -> wx.Colour:
    return wx.Colour(hex_string)


def _font(
    point_size: float,
    *,
    bold: bool = False,
    family: int = wx.FONTFAMILY_DEFAULT,
) -> wx.Font:
    info = wx.FontInfo(point_size).Family(family)
    if bold:
        info = info.Bold()
    return wx.Font(info)


class PreviewCanvas(wx.Panel):
    """Renders a :class:`Scene` with zoom (wheel), pan (drag) and fit (double-click)."""

    def __init__(self, parent: wx.Window, scene: Scene):
        super().__init__(parent, style=wx.FULL_REPAINT_ON_RESIZE)
        self._scene = scene
        self._scale = 1.0
        self._center_x = 0.0
        self._center_y = 0.0
        self._origin_x = 0.0
        self._origin_y = 0.0
        self._fitted = False
        self._user_view = False
        self._dragging = False
        self._drag_x = 0
        self._drag_y = 0
        self._font_cache: dict[tuple[int, bool], wx.Font] = {}
        self._hand_cursor = wx.Cursor(wx.CURSOR_HAND)
        self._arrow_cursor = wx.Cursor(wx.CURSOR_ARROW)

        self.SetBackgroundStyle(wx.BG_STYLE_PAINT)
        self.SetBackgroundColour(_colour(scene.background))
        self.SetMinSize(self.FromDIP(wx.Size(360, 280)))
        self.SetToolTip("Scroll to zoom, drag to pan, double-click to fit.")
        self.Bind(wx.EVT_PAINT, self._on_paint)
        self.Bind(wx.EVT_SIZE, self._on_size)
        self.Bind(wx.EVT_MOUSEWHEEL, self._on_wheel)
        self.Bind(wx.EVT_LEFT_DOWN, self._on_left_down)
        self.Bind(wx.EVT_LEFT_UP, self._on_left_up)
        self.Bind(wx.EVT_MOTION, self._on_motion)
        self.Bind(wx.EVT_LEFT_DCLICK, self._on_double_click)
        self.Bind(wx.EVT_MOUSE_CAPTURE_LOST, self._on_capture_lost)

    # View calculations
    def _fit_view(
        self, width: int | None = None, height: int | None = None
    ) -> tuple[float, float, float]:
        if width is None or height is None:
            cw, ch = self.GetClientSize()
            width = cw if width is None else width
            height = ch if height is None else height
        if width <= 10 or height <= 10:
            width, height = max(width, 420), max(height, 320)
        minx, miny, maxx, maxy = self._scene.bounds
        bw = max(maxx - minx, 0.5)
        bh = max(maxy - miny, 0.5)
        margin = max(24, int(self.FromDIP(26)))
        scale = min((width - 2 * margin) / bw, (height - 2 * margin) / bh)
        return max(scale, 0.05), (minx + maxx) / 2.0, (miny + maxy) / 2.0

    def fit(self, refresh: bool = True) -> None:
        scale, cx, cy = self._fit_view()
        self._scale = scale
        self._center_x = cx
        self._center_y = cy
        self._fitted = True
        self._user_view = False
        if refresh:
            self.Refresh()

    def _ensure_fit(self) -> None:
        if not self._fitted:
            self.fit(refresh=False)

    def zoom_at(self, factor: float, sx: float, sy: float) -> None:
        self._ensure_fit()
        width, height = self.GetClientSize()
        if width <= 2 or height <= 2:
            return
        world_x = self._center_x + (sx - width / 2.0) / self._scale
        world_y = self._center_y + (sy - height / 2.0) / self._scale
        fit_scale, _, _ = self._fit_view()
        new_scale = min(max(self._scale * factor, fit_scale * 0.08), fit_scale * 150.0)
        if abs(new_scale - self._scale) < 1e-12:
            return
        self._scale = new_scale
        self._center_x = world_x - (sx - width / 2.0) / self._scale
        self._center_y = world_y - (sy - height / 2.0) / self._scale
        self._user_view = True
        self.Refresh()

    # Events
    def _on_size(self, event: wx.SizeEvent) -> None:
        event.Skip()
        if not self._user_view:
            self.fit(refresh=False)
        self.Refresh()

    def _on_wheel(self, event: wx.MouseEvent) -> None:
        rotation = event.GetWheelRotation()
        if not rotation:
            return
        delta = event.GetWheelDelta() or 120
        steps = rotation / float(delta)
        position = event.GetPosition()
        self.zoom_at(1.15 ** steps, position.x, position.y)

    def _on_left_down(self, event: wx.MouseEvent) -> None:
        self._ensure_fit()
        self._dragging = True
        self._drag_x, self._drag_y = event.GetPosition()
        if not self.HasCapture():
            self.CaptureMouse()
        self.SetCursor(self._hand_cursor)

    def _on_motion(self, event: wx.MouseEvent) -> None:
        if not self._dragging or not event.Dragging() or not event.LeftIsDown():
            event.Skip()
            return
        x, y = event.GetPosition()
        dx = x - self._drag_x
        dy = y - self._drag_y
        self._drag_x, self._drag_y = x, y
        if dx or dy:
            self._center_x -= dx / self._scale
            self._center_y -= dy / self._scale
            self._user_view = True
            self.Refresh()

    def _on_left_up(self, event: wx.MouseEvent) -> None:
        self._end_drag()
        event.Skip()

    def _on_capture_lost(self, event: wx.MouseCaptureLostEvent) -> None:
        self._dragging = False
        self.SetCursor(self._arrow_cursor)

    def _end_drag(self) -> None:
        self._dragging = False
        if self.HasCapture():
            self.ReleaseMouse()
        self.SetCursor(self._arrow_cursor)

    def _on_double_click(self, event: wx.MouseEvent) -> None:
        self.fit()

    # Painting
    def _px_width(self, width_mm: float) -> int:
        return max(1, int(round(max(width_mm, 0.03) * self._scale)))

    def _font_for(self, pixel_height: float, bold: bool) -> wx.Font:
        key = (max(4, int(round(pixel_height))), bool(bold))
        font = self._font_cache.get(key)
        if font is None:
            point_size = max(3.0, key[0] * 0.75)
            font = _font(point_size, bold=bold, family=wx.FONTFAMILY_SWISS)
            if len(self._font_cache) > 256:
                self._font_cache.clear()
            self._font_cache[key] = font
        return font

    def _draw_message(self, gc: wx.GraphicsContext, width: int, height: int, text: str) -> None:
        gc.SetFont(_font(11.5), _colour(TEXT_MUTED))
        tw, th = gc.GetTextExtent(text)
        gc.DrawText(text, (width - tw) / 2.0, (height - th) / 2.0)

    def _draw_item(self, gc: wx.GraphicsContext, item) -> None:
        scale = self._scale
        ox = self._origin_x
        oy = self._origin_y
        if isinstance(item, LineItem):
            pen = wx.Pen(_colour(item.colour), self._px_width(item.width))
            pen.SetCap(wx.CAP_ROUND)
            gc.SetPen(pen)
            gc.StrokeLine(
                ox + item.x1 * scale,
                oy + item.y1 * scale,
                ox + item.x2 * scale,
                oy + item.y2 * scale,
            )
        elif isinstance(item, PolyItem):
            if len(item.points) < 2:
                return
            path = gc.CreatePath()
            x, y = item.points[0]
            path.MoveToPoint(ox + x * scale, oy + y * scale)
            for x, y in item.points[1:]:
                path.AddLineToPoint(ox + x * scale, oy + y * scale)
            if item.closed:
                path.CloseSubpath()
            pen = wx.Pen(_colour(item.colour), self._px_width(item.width))
            pen.SetJoin(wx.JOIN_ROUND)
            pen.SetCap(wx.CAP_ROUND)
            gc.SetPen(pen)
            if item.fill:
                gc.SetBrush(wx.Brush(_colour(item.fill)))
            else:
                gc.SetBrush(wx.TRANSPARENT_BRUSH)
            gc.DrawPath(path)
        elif isinstance(item, CircleItem):
            cx = ox + item.cx * scale
            cy = oy + item.cy * scale
            r = max(item.r * scale, 0.75)
            gc.SetPen(wx.Pen(_colour(item.colour), self._px_width(item.width)))
            if item.fill:
                gc.SetBrush(wx.Brush(_colour(item.fill)))
            else:
                gc.SetBrush(wx.TRANSPARENT_BRUSH)
            gc.DrawEllipse(cx - r, cy - r, 2.0 * r, 2.0 * r)
        elif isinstance(item, TextItem):
            if not item.text:
                return
            pixel_height = item.size * scale
            if pixel_height < 2.0:
                return
            gc.SetFont(self._font_for(pixel_height, item.bold), _colour(item.colour))
            tw, th = gc.GetTextExtent(item.text)
            if item.h_align == "left":
                tx = 0.0
            elif item.h_align == "right":
                tx = -tw
            else:
                tx = -tw / 2.0
            if item.v_align == "top":
                ty = 0.0
            elif item.v_align == "bottom":
                ty = -th
            else:
                ty = -th / 2.0
            gc.PushState()
            gc.Translate(ox + item.x * scale, oy + item.y * scale)
            if abs(item.angle) > 1e-6:
                gc.Rotate(-math.radians(item.angle))
            gc.DrawText(item.text, tx, ty)
            gc.PopState()

    def _render_scene(self, gc: wx.GraphicsContext, width: int, height: int) -> None:
        if not self._fitted:
            self.fit(refresh=False)
        self._origin_x = width / 2.0 - self._center_x * self._scale
        self._origin_y = height / 2.0 - self._center_y * self._scale
        if not self._scene.items:
            self._draw_message(gc, width, height, self._scene.empty_message)
            return
        for item in self._scene.items:
            self._draw_item(gc, item)

    def render_to_dc(
        self, dc: wx.DC, width: int, height: int, *, fit: bool = False
    ) -> None:
        """Draw the scene into an arbitrary DC (also used for off-screen checks)."""
        gc = wx.GraphicsContext.Create(dc)
        if gc is None:
            return
        gc.SetAntialiasMode(wx.ANTIALIAS_DEFAULT)
        if fit or not self._fitted:
            scale, cx, cy = self._fit_view(width, height)
            self._scale = scale
            self._center_x = cx
            self._center_y = cy
            self._fitted = True
            self._user_view = False
        self._render_scene(gc, width, height)

    def _on_paint(self, event: wx.PaintEvent) -> None:
        try:
            dc = wx.AutoBufferedPaintDC(self)
            dc.SetBackground(wx.Brush(_colour(self._scene.background)))
            dc.Clear()
            gc = wx.GraphicsContext.Create(dc)
            if gc is None:
                return
            gc.SetAntialiasMode(wx.ANTIALIAS_DEFAULT)
            width, height = self.GetClientSize()
            if width <= 2 or height <= 2:
                return
            self._render_scene(gc, width, height)
        except Exception:
            # A paint handler must never raise: wx would print to stderr.
            log_crash("Error while painting the preview:\n" + traceback.format_exc())


class PreviewDialog(wx.Dialog):
    """Modal preview of one part's symbol and footprint."""

    def __init__(self, parent: wx.Window, part: PartPreview):
        super().__init__(
            parent,
            title=f"{PLUGIN_NAME} - Preview {part.lcsc_id}",
            size=wx.Size(920, 720),
            style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER,
        )
        self.part = part
        self.download_requested = False
        self._finished = False
        d = self.FromDIP
        self.SetBackgroundColour(_colour(BODY_BG))
        self.SetMinSize(d(wx.Size(720, 560)))
        self.SetSize(d(wx.Size(920, 720)))
        self._build_ui()
        self.CentreOnParent()
        self.Bind(wx.EVT_CHAR_HOOK, self._on_char_hook)
        self.Bind(wx.EVT_CLOSE, self._on_close)

    def _build_ui(self) -> None:
        d = self.FromDIP
        part = self.part
        root = wx.BoxSizer(wx.VERTICAL)

        # Header
        header = wx.Panel(self)
        header.SetBackgroundColour(_colour(NAVY))
        header_sizer = wx.BoxSizer(wx.VERTICAL)
        title_text = f"{part.lcsc_id}  -  {part.symbol_name}"
        self.title_label = wx.StaticText(header, label=title_text)
        self.title_label.SetFont(_font(15, bold=True))
        self.title_label.SetForegroundColour(_colour("#FFFFFF"))
        self.title_label.SetToolTip(title_text)
        header_sizer.Add(self.title_label, 0, wx.EXPAND)

        description = " ".join((part.description or "").split())
        description_full = description or "No description available."
        description_short = (
            description_full if len(description_full) <= 130 else description_full[:127].rstrip() + "..."
        )
        self.desc_label = wx.StaticText(
            header,
            label=description_short,
            style=wx.ST_ELLIPSIZE_END | wx.ST_NO_AUTORESIZE,
        )
        self.desc_label.SetFont(_font(9.5))
        self.desc_label.SetForegroundColour(_colour("#CBD5E1"))
        self.desc_label.SetToolTip(description_full)
        header_sizer.Add(self.desc_label, 0, wx.EXPAND | wx.TOP, d(3))

        header_wrap = wx.BoxSizer(wx.VERTICAL)
        header_wrap.Add(header_sizer, 0, wx.EXPAND | wx.ALL, d(14))
        header.SetSizer(header_wrap)
        root.Add(header, 0, wx.EXPAND)

        accent = wx.Panel(self)
        accent.SetBackgroundColour(_colour(ACCENT))
        accent.SetMinSize(wx.Size(-1, d(4)))
        root.Add(accent, 0, wx.EXPAND)

        # Body
        body = wx.Panel(self)
        body.SetBackgroundColour(_colour(BODY_BG))
        body_sizer = wx.BoxSizer(wx.VERTICAL)
        pad = d(12)

        meta_full = (
            f"Symbol: {part.symbol_name}   |   Footprint: {part.footprint_name}   |   "
            f"Pins: {part.pin_count}   |   Pads: {part.pad_count}"
        )
        meta_short = meta_full if len(meta_full) <= 150 else meta_full[:147].rstrip() + "..."
        self.meta_label = wx.StaticText(
            body,
            label=meta_short,
            style=wx.ST_ELLIPSIZE_END | wx.ST_NO_AUTORESIZE,
        )
        self.meta_label.SetFont(_font(9.5, bold=True))
        self.meta_label.SetForegroundColour(_colour(TEXT_BODY))
        self.meta_label.SetToolTip(meta_full)
        body_sizer.Add(self.meta_label, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, pad)

        if part.warnings:
            warn_full = "Not shown in the preview: " + "; ".join(part.warnings)
            warn_short = warn_full if len(warn_full) <= 150 else warn_full[:147].rstrip() + "..."
            self.warn_label = wx.StaticText(
                body,
                label=warn_short,
                style=wx.ST_ELLIPSIZE_END | wx.ST_NO_AUTORESIZE,
            )
            self.warn_label.SetFont(_font(8.5))
            self.warn_label.SetForegroundColour(_colour(WARN))
            self.warn_label.SetToolTip(warn_full)
            body_sizer.Add(
                self.warn_label, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, d(5)
            )
        else:
            self.warn_label = None

        self.notebook = wx.Notebook(body)
        units = part.symbol_units or [("", part.symbol)]
        self._canvases = [
            self._add_canvas_page(f"Symbol {label}".strip(), scene) for label, scene in units
        ]
        self.symbol_canvas = self._canvases[0]
        self.footprint_canvas = self._add_canvas_page("Footprint", part.footprint)
        self._canvases.append(self.footprint_canvas)
        self.notebook.Bind(wx.EVT_NOTEBOOK_PAGE_CHANGED, self._on_page_changed)
        body_sizer.Add(self.notebook, 1, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, pad)

        # Toolbar and dialog actions
        tools = wx.BoxSizer(wx.HORIZONTAL)
        self.fit_btn = wx.Button(body, label="Fit view")
        self.fit_btn.SetMinSize(wx.Size(d(92), d(34)))
        self.fit_btn.SetToolTip("Fit the drawing to the window (or double-click the canvas).")
        self.fit_btn.Bind(wx.EVT_BUTTON, self._on_fit)
        tools.Add(self.fit_btn, 0, wx.ALIGN_CENTER_VERTICAL)

        hint = wx.StaticText(body, label="Scroll to zoom, drag to pan, double-click to fit.")
        hint.SetFont(_font(9))
        hint.SetForegroundColour(_colour(TEXT_MUTED))
        tools.Add(hint, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, d(10))
        tools.AddStretchSpacer(1)

        self.download_btn = wx.Button(body, label="Download")
        self.download_btn.SetFont(_font(10, bold=True))
        self.download_btn.SetMinSize(wx.Size(d(120), d(34)))
        self.download_btn.SetToolTip(
            "Close the preview and download the entered part(s) to the selected destination."
        )
        self.download_btn.Bind(wx.EVT_BUTTON, self._on_download_clicked)
        tools.Add(self.download_btn, 0, wx.ALIGN_CENTER_VERTICAL)

        self.close_btn = wx.Button(body, wx.ID_CLOSE, "Close")
        self.close_btn.SetMinSize(wx.Size(d(96), d(34)))
        self.close_btn.SetToolTip("Close the preview (Esc).")
        self.close_btn.Bind(wx.EVT_BUTTON, self._on_close_button)
        tools.Add(self.close_btn, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, d(8))
        body_sizer.Add(tools, 0, wx.EXPAND | wx.ALL, pad)

        body.SetSizer(body_sizer)
        root.Add(body, 1, wx.EXPAND)
        self.SetSizer(root)
        self.Layout()

    def _add_canvas_page(self, title: str, scene: Scene) -> PreviewCanvas:
        page = wx.Panel(self.notebook)
        page.SetBackgroundColour(_colour(scene.background))
        canvas = PreviewCanvas(page, scene)
        sizer = wx.BoxSizer(wx.VERTICAL)
        sizer.Add(canvas, 1, wx.EXPAND)
        page.SetSizer(sizer)
        self.notebook.AddPage(page, title)
        return canvas

    # Actions
    def _active_canvas(self) -> PreviewCanvas:
        index = self.notebook.GetSelection()
        if 0 <= index < len(self._canvases):
            return self._canvases[index]
        return self.symbol_canvas

    def _on_fit(self, event: wx.CommandEvent) -> None:
        self._active_canvas().fit()

    def _on_page_changed(self, event: wx.BookCtrlEvent) -> None:
        event.Skip()
        self._active_canvas().Refresh()

    def _finish(self, result: int) -> None:
        if self._finished:
            return
        self._finished = True
        if self.IsModal():
            self.EndModal(result)
        else:
            self.Hide()

    def cancel(self) -> None:
        """Close the preview without downloading (used when KiCad exits)."""
        self.download_requested = False
        self._finish(wx.ID_CANCEL)

    def _on_download_clicked(self, event: wx.CommandEvent) -> None:
        self.download_requested = True
        self._finish(wx.ID_OK)

    def _on_close_button(self, event: wx.CommandEvent) -> None:
        self._finish(wx.ID_CANCEL)

    def _on_close(self, event: wx.CloseEvent) -> None:
        self._finish(wx.ID_CANCEL)

    def _on_char_hook(self, event: wx.KeyEvent) -> None:
        if event.GetKeyCode() == wx.WXK_ESCAPE:
            self._finish(wx.ID_CANCEL)
            return
        event.Skip()
