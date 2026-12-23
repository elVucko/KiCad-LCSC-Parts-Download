"""wxPython user interface for LCSC.

The dialog runs inside its own process (started by KiCad 11's plugin manager),
so it creates its own ``wx.App`` and modal loop.
"""
from __future__ import annotations

import contextlib
import ctypes
import io
import logging
import os
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Callable

import wx

from . import PLUGIN_IDENTIFIER, PLUGIN_NAME, PLUGIN_VERSION
from .bootstrap import install_stream_guards, log_crash
from .instance_lock import PluginInstanceLock
from .core import (
    AppSettings,
    BoardContext,
    DownloadOutcome,
    DownloadPreflightError,
    SettingsStore,
    collect_output_summary,
    default_library_dir,
    is_within_project,
    make_project_portable,
    parse_lcsc_ids,
    query_board_context,
    run_download,
    tokenize_lcsc_ids,
)
from .preview import PartPreview, fetch_part_preview
from .preview_ui import PreviewDialog

_log = logging.getLogger("lcsc_parts")

PACKAGE_DIR = Path(__file__).resolve().parent
PLUGIN_DIR = PACKAGE_DIR.parent
ICONS_DIR = PLUGIN_DIR / "icons"

NAVY = "#0F172A"
ACCENT = "#14B8A6"
ACCENT_TEXT = "#0F766E"
BODY_BG = "#F3F5FA"
CARD_BG = "#FFFFFF"
CARD_BORDER = "#D7DEE8"
TEXT = "#0F172A"
TEXT_BODY = "#334155"
TEXT_MUTED = "#64748B"
SUCCESS = "#047857"
DANGER = "#B91C1C"
WARN = "#B45309"
BUSY = "#1D4ED8"
LOG_BG = "#0B1220"
LOG_TS = "#64748B"
LOG_COLOURS = {
    "info": "#CBD5E1",
    "debug": "#7C8BA1",
    "warn": "#FBBF24",
    "error": "#F87171",
    "ok": "#34D399",
}
STATUS_COLOURS = {
    "idle": "#475569",
    "ok": SUCCESS,
    "error": DANGER,
    "busy": BUSY,
    "warn": WARN,
}

RELATIVE_TIP_ON = (
    "Adds --project-relative to easyeda2kicad: footprints store the 3D model path as "
    "${KIPRJMOD}/... so the whole project folder can be moved or zipped."
)
RELATIVE_TIP_OFF = (
    "Available only when the library folder is inside the open KiCad project folder."
)


# Small wx helpers
def _colour(hex_string: str) -> wx.Colour:
    return wx.Colour(hex_string)


def _font(
    point_size: float,
    *,
    bold: bool = False,
    family: int = wx.FONTFAMILY_DEFAULT,
    face: str | None = None,
) -> wx.Font:
    info = wx.FontInfo(point_size).Family(family)
    if bold:
        info = info.Bold()
    if face:
        info = info.FaceName(face)
    return wx.Font(info)


def _mono_font(point_size: float = 9.5) -> wx.Font:
    face = "Consolas" if sys.platform == "win32" else None
    return _font(point_size, family=wx.FONTFAMILY_TELETYPE, face=face)


def _enable(ctrl: wx.Window, flag: bool) -> None:
    flag = bool(flag)
    if ctrl.IsEnabled() != flag:
        ctrl.Enable(flag)


class _CardPanel(wx.Panel):
    """Flat panel with a 1 px border and rounded corners."""

    def __init__(self, parent: wx.Window, *, bg: str, border: str, radius: int = 8):
        super().__init__(parent, style=wx.TAB_TRAVERSAL)
        self._bg = _colour(bg)
        self._border = _colour(border)
        self._radius = int(radius)
        self._border_width = max(1, self.FromDIP(1))
        self.SetBackgroundColour(self._bg)
        self.SetBackgroundStyle(wx.BG_STYLE_PAINT)
        self.Bind(wx.EVT_PAINT, self._on_paint)
        self.Bind(wx.EVT_SIZE, self._on_size)

    def _on_size(self, event: wx.SizeEvent) -> None:
        event.Skip()
        self.Refresh()

    def _on_paint(self, event: wx.PaintEvent) -> None:
        try:
            dc = wx.AutoBufferedPaintDC(self)
            dc.SetBackground(wx.Brush(self._bg))
            dc.Clear()
            width, height = self.GetClientSize()
            if width < 2 or height < 2:
                return
            bw = int(self._border_width)
            dc.SetPen(wx.Pen(self._border, bw))
            dc.SetBrush(wx.TRANSPARENT_BRUSH)
            # wx.DC drawing methods require integer coordinates/sizes.
            half = bw // 2
            rect_w = max(1, int(width) - bw)
            rect_h = max(1, int(height) - bw)
            radius = int(self._radius)
            if radius > 0:
                dc.DrawRoundedRectangle(half, half, rect_w, rect_h, radius)
            else:
                dc.DrawRectangle(half, half, rect_w, rect_h)
        except Exception:
            # A paint handler must never raise: wx would print the traceback to
            # stderr, which is an unread pipe when launched from KiCad.
            log_crash("Error while painting a card panel:\n" + traceback.format_exc())


# Logging bridges
class _LogBridge(logging.Handler):
    def __init__(self, post: Callable[[str, str], None]):
        super().__init__()
        self._post = post
        self.setFormatter(logging.Formatter("%(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = self.format(record)
        except Exception:
            message = record.getMessage()
        if record.levelno >= logging.ERROR:
            level = "error"
        elif record.levelno >= logging.WARNING:
            level = "warn"
        elif record.levelno < logging.INFO:
            level = "debug"
        else:
            level = "info"
        self._post(message, level)


class _StreamBridge(io.TextIOBase):
    """File-like object that forwards complete lines (used for stdout/stderr)."""

    def __init__(self, post: Callable[[str, str], None], level: str):
        self._post = post
        self._level = level
        self._buffer = ""

    def writable(self) -> bool:
        return True

    def write(self, text: Any) -> int:  # type: ignore[override]
        if not isinstance(text, str):
            text = str(text)
        self._buffer += text
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            if line.strip():
                self._post(line.rstrip(), self._level)
        return len(text)

    def flush(self) -> None:
        if self._buffer.strip():
            self._post(self._buffer.rstrip(), self._level)
        self._buffer = ""


class MainDialog(wx.Dialog):
    def __init__(
        self,
        parent: wx.Window | None,
        *,
        kicad: Any,
        ctx: BoardContext,
        kicad_caption: str,
        settings_store: SettingsStore,
    ):
        super().__init__(
            parent,
            title=PLUGIN_NAME,
            size=wx.Size(760, 680),
            style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER,
        )
        self.kicad = kicad
        self.ctx = ctx
        self.project_dir = ctx.project_dir
        self.default_dir = default_library_dir(ctx)
        self.settings_store = settings_store
        self._busy = False
        self._closing = False
        self._busy_custom: bool | None = None
        self._busy_kind: str | None = None
        self._worker: threading.Thread | None = None
        self._cancel_event = threading.Event()
        self._download_process: subprocess.Popen[str] | None = None
        self._ids_valid = False
        self._last_outcome: DownloadOutcome | None = None

        self._pulse_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self._on_pulse, self._pulse_timer)
        self.Bind(wx.EVT_CLOSE, self._on_close)
        self.Bind(wx.EVT_CHAR_HOOK, self._on_char_hook)

        self.SetBackgroundColour(_colour(BODY_BG))
        self.SetMinSize(self.FromDIP(wx.Size(680, 600)))
        self.SetSize(self.FromDIP(wx.Size(760, 680)))
        self._apply_window_icons()
        self._build_ui(kicad_caption)
        self._load_settings()
        self._on_ids_changed()

        # Log bridge (easyeda2kicad + our core module log through the root logger)
        self._log_handler = _LogBridge(self._post_log)
        root_logger = logging.getLogger()
        root_logger.addHandler(self._log_handler)
        if root_logger.level == logging.NOTSET or root_logger.level > logging.INFO:
            root_logger.setLevel(logging.INFO)

        self._write_welcome_log()

        # Close together with KiCad (only when we are connected to it).
        self._kicad_gone = False
        self._modal_open = False
        self._preview_dialog: PreviewDialog | None = None
        self._monitor = None
        if kicad is not None:
            from .kicad_monitor import KiCadMonitor

            self._monitor = KiCadMonitor(kicad, lambda: wx.CallAfter(self._on_kicad_gone))
            self._monitor.start()

    def _on_kicad_gone(self) -> None:
        if self._closing:
            return
        self._kicad_gone = True
        if self._busy:
            what = "preview" if self._busy_kind == "preview" else "download"
            self._append_log_ui(
                f"KiCad was closed. The window will close after the {what}.", "warn"
            )
        elif self._preview_dialog is not None:
            # Closing the preview lets _show_preview close the main window.
            self._preview_dialog.cancel()
        elif not self._modal_open:
            self.Close()

    # UI
    def _apply_window_icons(self) -> None:
        bundle = wx.IconBundle()
        for name in ("app_icon_32.png", "app_icon_48.png", "app_icon_64.png", "app_icon_128.png", "app_icon_256.png"):
            path = ICONS_DIR / name
            if not path.is_file():
                continue
            try:
                icon = wx.Icon(str(path), wx.BITMAP_TYPE_PNG)
                if icon.IsOk():
                    bundle.AddIcon(icon)
            except Exception:
                pass
        try:
            if bundle.GetIconCount() > 0:
                self.SetIcons(bundle)
        except Exception:
            log_crash("Could not set window icons:\n" + traceback.format_exc())

    def _load_header_bitmap(self) -> wx.Bitmap | None:
        path = ICONS_DIR / "app_icon_64.png"
        if not path.is_file():
            return None
        try:
            image = wx.Image(str(path), wx.BITMAP_TYPE_PNG)
            if not image.IsOk():
                return None
            size = self.FromDIP(44)
            image = image.Scale(size, size, wx.IMAGE_QUALITY_HIGH)
            return wx.Bitmap(image)
        except Exception:
            return None

    def _build_ui(self, kicad_caption: str) -> None:
        d = self.FromDIP
        root = wx.BoxSizer(wx.VERTICAL)

        # Header
        header = wx.Panel(self)
        header.SetBackgroundColour(_colour(NAVY))
        header_sizer = wx.BoxSizer(wx.HORIZONTAL)

        bitmap = self._load_header_bitmap()
        if bitmap is not None:
            header_sizer.Add(
                wx.StaticBitmap(header, bitmap=bitmap),
                0,
                wx.ALIGN_CENTER_VERTICAL | wx.RIGHT,
                d(14),
            )

        titles = wx.BoxSizer(wx.VERTICAL)
        title = wx.StaticText(header, label=PLUGIN_NAME)
        title.SetFont(_font(17, bold=True))
        title.SetForegroundColour(_colour("#FFFFFF"))
        subtitle = wx.StaticText(
            header, label="LCSC to KiCad symbol, footprint & 3D model"
        )
        subtitle.SetFont(_font(9.5))
        subtitle.SetForegroundColour(_colour("#94A3B8"))
        titles.Add(title, 0)
        titles.Add(subtitle, 0, wx.TOP, d(2))
        header_sizer.Add(titles, 1, wx.ALIGN_CENTER_VERTICAL)

        meta = wx.BoxSizer(wx.VERTICAL)
        env_label = wx.StaticText(header, label=f"{kicad_caption}  |  v{PLUGIN_VERSION}")
        env_label.SetFont(_font(9))
        env_label.SetForegroundColour(_colour("#94A3B8"))
        meta.Add(env_label, 0, wx.ALIGN_RIGHT)
        header_sizer.Add(meta, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, d(14))

        header_wrap = wx.BoxSizer(wx.VERTICAL)
        header_wrap.Add(header_sizer, 0, wx.EXPAND | wx.ALL, d(14))
        header.SetSizer(header_wrap)
        root.Add(header, 0, wx.EXPAND)

        accent = wx.Panel(self)
        accent.SetBackgroundColour(_colour(ACCENT))
        accent.SetMinSize(wx.Size(-1, d(4)))
        root.Add(accent, 0, wx.EXPAND)

        # Main controls
        body = wx.Panel(self)
        body.SetBackgroundColour(_colour(BODY_BG))
        self.body = body
        content = wx.BoxSizer(wx.VERTICAL)
        pad = d(12)

        # LCSC input card
        self.id_card = _CardPanel(body, bg=CARD_BG, border=CARD_BORDER, radius=d(8))
        id_sizer = wx.BoxSizer(wx.VERTICAL)

        id_row = wx.BoxSizer(wx.HORIZONTAL)
        id_title = wx.StaticText(self.id_card, label="LCSC part number(s)")
        id_title.SetFont(_font(10, bold=True))
        id_title.SetForegroundColour(_colour(TEXT))
        id_row.Add(id_title, 0, wx.ALIGN_CENTER_VERTICAL)
        id_row.AddStretchSpacer(1)
        self.id_state_label = wx.StaticText(self.id_card, label="")
        self.id_state_label.SetFont(_font(9))
        id_row.Add(self.id_state_label, 0, wx.ALIGN_CENTER_VERTICAL)
        id_sizer.Add(id_row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, pad)

        self.id_input = wx.TextCtrl(self.id_card, style=wx.TE_PROCESS_ENTER)
        self.id_input.SetFont(_font(11.5))
        self.id_input.SetHint("e.g. C2040 or C2040, C25804")
        self.id_input.SetMinSize(wx.Size(-1, d(34)))
        self.id_input.SetToolTip(
            "LCSC part number(s): the letter C followed by digits. "
            "Several parts can be entered separated by commas or spaces."
        )
        self.id_input.Bind(wx.EVT_TEXT, self._on_ids_changed)
        self.id_input.Bind(wx.EVT_TEXT_ENTER, self._on_download)
        id_sizer.Add(self.id_input, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, d(7))

        id_hint = wx.StaticText(
            self.id_card,
            label="Enter one or more LCSC IDs (C + digits), separated by commas or spaces. Press Enter to start.",
        )
        id_hint.SetFont(_font(8.5))
        id_hint.SetForegroundColour(_colour(TEXT_MUTED))
        id_sizer.Add(id_hint, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, d(6))
        id_sizer.AddSpacer(pad)
        self.id_card.SetSizer(id_sizer)
        content.Add(self.id_card, 0, wx.EXPAND)

        # Destination card
        self.dest_card = _CardPanel(body, bg=CARD_BG, border=CARD_BORDER, radius=d(8))
        dest_sizer = wx.BoxSizer(wx.VERTICAL)
        dest_title = wx.StaticText(self.dest_card, label="DOWNLOAD DESTINATION")
        dest_title.SetFont(_font(8.5, bold=True))
        dest_title.SetForegroundColour(_colour(ACCENT_TEXT))
        dest_sizer.Add(dest_title, 0, wx.LEFT | wx.RIGHT | wx.TOP, pad)

        grid = wx.GridBagSizer(d(6), d(8))
        self.rb_default = wx.RadioButton(
            self.dest_card, label="Project default folder (libs/easyeda)", style=wx.RB_GROUP
        )
        self.rb_default.SetFont(_font(9.5))
        grid.Add(self.rb_default, (0, 0), (1, 3), wx.ALIGN_CENTER_VERTICAL)

        self.default_path_label = wx.StaticText(
            self.dest_card, label="", style=wx.ST_ELLIPSIZE_MIDDLE | wx.ST_NO_AUTORESIZE
        )
        self.default_path_label.SetFont(_font(9))
        if self.default_dir is not None:
            default_text = str(self.default_dir)
            self.default_path_label.SetLabel(default_text)
            self.default_path_label.SetToolTip(default_text)
            self.default_path_label.SetForegroundColour(_colour(TEXT_BODY))
        else:
            default_text = "Unavailable - no saved project was found. Save the project or use a custom folder."
            self.default_path_label.SetLabel(default_text)
            self.default_path_label.SetToolTip(default_text)
            self.default_path_label.SetForegroundColour(_colour(WARN))
        grid.Add(
            self.default_path_label,
            (1, 0),
            (1, 3),
            wx.EXPAND | wx.LEFT | wx.RIGHT,
            d(24),
        )

        self.rb_custom = wx.RadioButton(self.dest_card, label="Custom folder:")
        self.rb_custom.SetFont(_font(9.5))
        self.rb_custom.Bind(wx.EVT_RADIOBUTTON, self._on_radio_changed)
        self.rb_default.Bind(wx.EVT_RADIOBUTTON, self._on_radio_changed)
        grid.Add(self.rb_custom, (2, 0), (1, 1), wx.ALIGN_CENTER_VERTICAL)

        self.custom_path_ctrl = wx.TextCtrl(self.dest_card, style=wx.TE_PROCESS_ENTER)
        self.custom_path_ctrl.SetFont(_font(9.5))
        self.custom_path_ctrl.SetHint("Choose or paste a folder path")
        self.custom_path_ctrl.SetMinSize(wx.Size(d(240), d(28)))
        self.custom_path_ctrl.SetToolTip(
            "Folder in which easyeda.kicad_sym, easyeda.pretty and easyeda.3dshapes are stored. "
            "It is created if it does not exist."
        )
        self.custom_path_ctrl.Bind(wx.EVT_TEXT, self._on_custom_text_changed)
        self.custom_path_ctrl.Bind(wx.EVT_TEXT_ENTER, self._on_download)
        grid.Add(self.custom_path_ctrl, (2, 1), (1, 1), wx.EXPAND | wx.ALIGN_CENTER_VERTICAL)

        self.browse_btn = wx.Button(self.dest_card, label="Browse...")
        self.browse_btn.SetToolTip("Pick an existing folder for the easyeda library.")
        self.browse_btn.Bind(wx.EVT_BUTTON, self._on_browse)
        grid.Add(self.browse_btn, (2, 2), (1, 1), wx.ALIGN_CENTER_VERTICAL)

        self.project_relative_cb = wx.CheckBox(
            self.dest_card,
            label="Store 3D model links relative to the project (${KIPRJMOD})",
        )
        self.project_relative_cb.SetFont(_font(9.5))
        self.project_relative_cb.Bind(wx.EVT_CHECKBOX, self._on_relative_changed)
        grid.Add(self.project_relative_cb, (3, 0), (1, 3), wx.TOP, d(8))

        self.overwrite_cb = wx.CheckBox(
            self.dest_card,
            label="Allow replacing existing symbols, footprints, and 3D models",
        )
        self.overwrite_cb.SetFont(_font(9.5))
        self.overwrite_cb.SetToolTip(
            "Off (recommended): parts already present in the library are skipped, so any "
            "symbol or footprint you edited in KiCad is never replaced.\n"
            "On: existing parts are downloaded again and replaced."
        )
        grid.Add(self.overwrite_cb, (4, 0), (1, 3), wx.TOP, d(8))

        self.outputs_label = wx.StaticText(
            self.dest_card,
            label="Creates easyeda.kicad_sym, easyeda.pretty/ and easyeda.3dshapes/ in the selected folder.",
        )
        self.outputs_label.SetFont(_font(8.5))
        self.outputs_label.SetForegroundColour(_colour(TEXT_MUTED))
        grid.Add(self.outputs_label, (5, 0), (1, 3), wx.EXPAND | wx.TOP, d(6))
        grid.AddGrowableCol(1, 1)
        dest_sizer.Add(grid, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, d(10))
        dest_sizer.AddSpacer(pad)
        self.dest_card.SetSizer(dest_sizer)
        content.Add(self.dest_card, 0, wx.EXPAND | wx.TOP, d(10))

        # Action buttons
        actions = wx.BoxSizer(wx.HORIZONTAL)
        self.download_btn = wx.Button(body, label="Download")
        self.download_btn.SetFont(_font(10.5, bold=True))
        self.download_btn.SetMinSize(wx.Size(d(150), d(38)))
        self.download_btn.SetToolTip("Download the part(s) into the selected destination folder.")
        self.download_btn.Bind(wx.EVT_BUTTON, self._on_download)
        actions.Add(self.download_btn, 0, wx.ALIGN_CENTER_VERTICAL)

        self.preview_btn = wx.Button(body, label="Preview")
        self.preview_btn.SetMinSize(wx.Size(d(110), d(38)))
        self.preview_btn.SetToolTip(
            "Show the symbol and footprint of the first entered LCSC ID without saving anything."
        )
        self.preview_btn.Bind(wx.EVT_BUTTON, self._on_preview)
        actions.Add(self.preview_btn, 0, wx.LEFT | wx.ALIGN_CENTER_VERTICAL, d(8))

        self.open_btn = wx.Button(body, label="Open folder")
        self.open_btn.SetMinSize(wx.Size(d(120), d(38)))
        self.open_btn.SetToolTip("Open the destination folder in the file manager.")
        self.open_btn.Bind(wx.EVT_BUTTON, self._on_open_folder)
        actions.Add(self.open_btn, 0, wx.LEFT | wx.ALIGN_CENTER_VERTICAL, d(8))
        actions.AddStretchSpacer(1)

        self.clear_btn = wx.Button(body, label="Clear log")
        self.clear_btn.SetMinSize(wx.Size(-1, d(38)))
        self.clear_btn.SetToolTip("Clear the activity log.")
        self.clear_btn.Bind(wx.EVT_BUTTON, self._on_clear_log)
        actions.Add(self.clear_btn, 0, wx.ALIGN_CENTER_VERTICAL)

        self.close_btn = wx.Button(body, wx.ID_CLOSE, "Close")
        self.close_btn.SetMinSize(wx.Size(d(96), d(38)))
        self.close_btn.SetToolTip("Close this window (Esc).")
        self.close_btn.Bind(wx.EVT_BUTTON, self._on_close_button)
        actions.Add(self.close_btn, 0, wx.LEFT | wx.ALIGN_CENTER_VERTICAL, d(8))
        content.Add(actions, 0, wx.EXPAND | wx.TOP, d(12))

        # Progress gauge (hidden while idle)
        self.gauge = wx.Gauge(body, range=100, style=wx.GA_HORIZONTAL | wx.GA_SMOOTH)
        self.gauge.SetMinSize(wx.Size(-1, d(10)))
        self.gauge.Hide()
        content.Add(self.gauge, 0, wx.EXPAND | wx.TOP, d(8))

        # Activity log
        log_title = wx.StaticText(body, label="ACTIVITY LOG")
        log_title.SetFont(_font(8.5, bold=True))
        log_title.SetForegroundColour(_colour(ACCENT_TEXT))
        content.Add(log_title, 0, wx.LEFT | wx.TOP, d(12))

        self.log_card = _CardPanel(body, bg=LOG_BG, border="#1E293B", radius=d(8))
        log_sizer = wx.BoxSizer(wx.VERTICAL)
        self.log = wx.TextCtrl(
            self.log_card,
            value="",
            style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_RICH2 | wx.BORDER_NONE,
        )
        self.log.SetBackgroundColour(_colour(LOG_BG))
        self.log.SetForegroundColour(_colour(LOG_COLOURS["info"]))
        self.log.SetFont(_mono_font(9.5))
        self.log.SetMinSize(wx.Size(-1, d(150)))
        self.log.SetToolTip("Download log. Right-click to copy text.")
        log_sizer.Add(self.log, 1, wx.EXPAND | wx.ALL, d(6))
        self.log_card.SetSizer(log_sizer)
        content.Add(self.log_card, 1, wx.EXPAND | wx.TOP, d(6))

        # Status line
        self.status_label = wx.StaticText(
            body, label="Ready", style=wx.ST_ELLIPSIZE_MIDDLE | wx.ST_NO_AUTORESIZE
        )
        self.status_label.SetFont(_font(9.5, bold=True))
        self.status_label.SetForegroundColour(_colour(STATUS_COLOURS["idle"]))
        content.Add(self.status_label, 0, wx.EXPAND | wx.TOP, d(8))

        body_wrap = wx.BoxSizer(wx.VERTICAL)
        body_wrap.Add(content, 1, wx.EXPAND | wx.ALL, d(14))
        body.SetSizer(body_wrap)
        root.Add(body, 1, wx.EXPAND)

        self.SetSizer(root)
        self.Layout()

    # Settings
    def _load_settings(self) -> None:
        settings = self.settings_store.load()
        self.custom_path_ctrl.ChangeValue(settings.custom_folder)
        if settings.use_custom_folder:
            self.rb_custom.SetValue(True)
        else:
            self.rb_default.SetValue(True)
        # The user's choice is kept separately: the checkbox is cleared while it
        # does not apply (destination outside the project).
        self._relative_pref = bool(settings.relative_3d)
        self.project_relative_cb.SetValue(self._relative_pref)

    def _current_settings(self) -> AppSettings:
        return AppSettings(
            use_custom_folder=self._using_custom_folder(),
            custom_folder=self.custom_path_ctrl.GetValue().strip(),
            relative_3d=self._relative_pref,
        )

    def _save_settings(self) -> None:
        self.settings_store.save(self._current_settings())

    # Logging
    def _post_log(self, text: str, level: str = "info") -> None:
        """Thread-safe: queue a log line on the UI thread."""
        wx.CallAfter(self._append_log_ui, text, level)

    def _append_log_ui(self, text: str, level: str = "info") -> None:
        if self._closing:
            return
        colour = _colour(LOG_COLOURS.get(level, LOG_COLOURS["info"]))
        timestamp = time.strftime("%H:%M:%S")
        lines = (text or "").rstrip("\n").split("\n") or [""]
        for index, line in enumerate(lines):
            prefix = f"[{timestamp}] " if index == 0 else " " * (len(timestamp) + 3)
            chunk = prefix + line + "\n"
            start = self.log.GetLastPosition()
            self.log.AppendText(chunk)
            prefix_end = start + len(prefix)
            end = start + len(chunk)
            self.log.SetStyle(start, prefix_end, wx.TextAttr(_colour(LOG_TS)))
            self.log.SetStyle(prefix_end, end, wx.TextAttr(colour))
        self.log.ShowPosition(self.log.GetLastPosition())

    def _write_welcome_log(self) -> None:
        self._append_log_ui(f"{PLUGIN_NAME} ready.", "ok")
        if self.ctx.error:
            self._append_log_ui(f"KiCad IPC API not available: {self.ctx.error}", "warn")
            self._append_log_ui("Custom folder downloads still work without the IPC API.", "info")
        elif self.ctx.board_path is not None:
            self._append_log_ui(f"Board: {self.ctx.board_path}", "info")
        elif self.ctx.from_schematic:
            self._append_log_ui("Opened from the Schematic Editor.", "info")
        else:
            self._append_log_ui(
                "The open board has not been saved to disk yet - save the project or choose a custom folder.",
                "warn",
            )
        if self.project_dir is not None:
            self._append_log_ui(f"Project folder: {self.project_dir}", "debug")
        if self.default_dir is not None:
            self._append_log_ui(f"Project default folder: {self.default_dir}", "info")

    # Status
    def _set_status(self, text: str, kind: str = "idle") -> None:
        self.status_label.SetLabel(text)
        self.status_label.SetToolTip(text)
        self.status_label.SetForegroundColour(
            _colour(STATUS_COLOURS.get(kind, STATUS_COLOURS["idle"]))
        )
        self.status_label.Refresh()

    # Destination state
    def _using_custom_folder(self) -> bool:
        """Selected destination mode, frozen while a download is running."""
        if self._busy and self._busy_custom is not None:
            return self._busy_custom
        return bool(self.rb_custom.GetValue())

    def _current_library_dir(self) -> tuple[Path | None, str | None]:
        """Resolve the currently selected destination folder (or explain why not)."""
        if self._using_custom_folder():
            raw = self.custom_path_ctrl.GetValue().strip()
            if not raw:
                return None, "Choose a custom library folder first."
            path = Path(os.path.expandvars(raw)).expanduser()
            if not path.is_absolute():
                return None, "The custom folder must be an absolute path."
            return path, None
        if self.default_dir is None:
            return (
                None,
                "No saved project was found - save the project or choose a custom folder.",
            )
        return self.default_dir, None

    def _refresh_ui(self) -> None:
        """Enable/disable controls and checkboxes according to the current state."""
        busy = self._busy
        custom_active = self._using_custom_folder()
        _enable(self.id_input, not busy)
        # Note: radio buttons are intentionally NOT disabled while busy.
        # wxMSW automatically checks another radio button in the group when the
        # selected one is disabled, which would silently switch the destination
        # mode. _on_radio_changed ignores and reverts clicks while busy instead.
        _enable(self.custom_path_ctrl, not busy and custom_active)
        _enable(self.browse_btn, not busy and custom_active)

        library_dir, error = self._current_library_dir()
        inside_project = bool(
            library_dir is not None and is_within_project(library_dir, self.project_dir)
        )
        wanted = inside_project and self._relative_pref
        if self.project_relative_cb.GetValue() != wanted:
            self.project_relative_cb.SetValue(wanted)
        _enable(self.project_relative_cb, not busy and inside_project)
        tip = RELATIVE_TIP_ON if inside_project else RELATIVE_TIP_OFF
        if self.project_relative_cb.GetToolTipText() != tip:
            self.project_relative_cb.SetToolTip(tip)

        _enable(self.overwrite_cb, not busy)
        _enable(self.download_btn, not busy and self._ids_valid and error is None)
        _enable(self.preview_btn, not busy and self._ids_valid)
        _enable(self.open_btn, not busy and library_dir is not None and library_dir.is_dir())
        _enable(self.clear_btn, not busy)
        _enable(self.close_btn, not busy)

    def _set_busy(self, busy: bool, kind: str = "download") -> None:
        busy = bool(busy)
        if busy and not self._busy:
            # Freeze the destination mode chosen before the download started.
            self._busy_custom = bool(self.rb_custom.GetValue())
        self._busy = busy
        self._busy_kind = kind if busy else None
        if self._busy:
            self.gauge.SetValue(0)
            self.gauge.Show()
            self.download_btn.SetLabel("Downloading..." if kind == "download" else "Download")
            self.preview_btn.SetLabel("Loading preview..." if kind == "preview" else "Preview")
            self._pulse_timer.Start(110)
        else:
            self._pulse_timer.Stop()
            self.gauge.Hide()
            self.download_btn.SetLabel("Download")
            self.preview_btn.SetLabel("Preview")
        self._refresh_ui()
        self.body.Layout()
        self.Layout()
        if not self._busy:
            self._busy_custom = None

    # Events
    def _on_ids_changed(self, event: wx.CommandEvent | None = None) -> None:
        text = self.id_input.GetValue()
        tokens = tokenize_lcsc_ids(text)
        ids, invalid = parse_lcsc_ids(text)
        if not tokens:
            self._ids_valid = False
            self.id_state_label.SetLabel("Enter an LCSC ID")
            self.id_state_label.SetForegroundColour(_colour(TEXT_MUTED))
            self.id_state_label.SetToolTip("")
        elif invalid:
            self._ids_valid = False
            shown = invalid[0] if len(invalid) == 1 else f"{invalid[0]} (+{len(invalid) - 1} more)"
            self.id_state_label.SetLabel(f"Invalid LCSC ID: {shown}")
            self.id_state_label.SetForegroundColour(_colour(DANGER))
            self.id_state_label.SetToolTip(
                "Expected the letter C followed by digits, for example C2040. "
                "Invalid: " + ", ".join(invalid)
            )
        else:
            self._ids_valid = True
            extra = " (duplicates skipped)" if len(ids) < len(tokens) else ""
            if len(ids) <= 3:
                label = "Ready: " + ", ".join(ids)
            else:
                label = f"Ready: {len(ids)} parts"
            self.id_state_label.SetLabel(label + extra)
            self.id_state_label.SetForegroundColour(_colour(SUCCESS))
            self.id_state_label.SetToolTip("Parts to download: " + ", ".join(ids) + extra)
        self._refresh_ui()
        if event is not None:
            event.Skip()

    def _on_radio_changed(self, event: wx.CommandEvent) -> None:
        if self._busy:
            # Destination mode is locked during a download. Restore the
            # selection that was active when the download started.
            if self._busy_custom:
                self.rb_custom.SetValue(True)
            else:
                self.rb_default.SetValue(True)
            self._refresh_ui()
            return
        event.Skip()
        self._refresh_ui()
        self._save_settings()
        library_dir, error = self._current_library_dir()
        if error is None and library_dir is not None:
            self._set_status(f"Destination: {library_dir}", "idle")

    def _on_relative_changed(self, event: wx.CommandEvent) -> None:
        self._relative_pref = bool(self.project_relative_cb.GetValue())
        self._save_settings()

    def _on_custom_text_changed(self, event: wx.CommandEvent) -> None:
        event.Skip()
        self._refresh_ui()

    def _on_browse(self, event: wx.CommandEvent) -> None:
        start: Path | None = None
        candidates: list[str] = [self.custom_path_ctrl.GetValue().strip()]
        current_dir, _ = self._current_library_dir()
        if current_dir is not None:
            candidates.append(str(current_dir))
        if self.default_dir is not None:
            candidates.append(str(self.default_dir))
        if self.project_dir is not None:
            candidates.append(str(self.project_dir))
        for candidate in candidates:
            if not candidate:
                continue
            try:
                path = Path(os.path.expandvars(candidate)).expanduser()
                if path.is_file():
                    path = path.parent
                while not path.is_dir() and path != path.parent:
                    path = path.parent
                if path.is_dir():
                    start = path
                    break
            except OSError:
                continue
        if start is None:
            start = Path.home()
        dialog = wx.DirDialog(
            self,
            "Select the folder for the easyeda library",
            defaultPath=str(start),
            style=wx.DD_DEFAULT_STYLE | wx.DD_DIR_MUST_EXIST,
        )
        self._modal_open = True
        try:
            if dialog.ShowModal() == wx.ID_OK:
                chosen = dialog.GetPath()
                self.custom_path_ctrl.ChangeValue(chosen)
                self.rb_custom.SetValue(True)
                self._refresh_ui()
                self._save_settings()
                self._set_status(f"Custom folder selected: {chosen}", "idle")
        finally:
            self._modal_open = False
            dialog.Destroy()
            if self._kicad_gone:
                wx.CallAfter(self.Close)

    def _on_download(self, event: wx.CommandEvent | None = None) -> None:
        if self._busy:
            return
        ids, invalid = parse_lcsc_ids(self.id_input.GetValue())
        self._ids_valid = bool(ids) and not invalid
        if not self._ids_valid:
            self._refresh_ui()
            if invalid:
                message = (
                    f"Invalid LCSC ID(s): {', '.join(invalid)}. "
                    "Use the letter C followed by digits, e.g. C2040."
                )
            else:
                message = "Enter at least one LCSC ID first (e.g. C2040)."
            self._set_status(message, "error")
            wx.Bell()
            self.id_input.SetFocus()
            return
        library_dir, error = self._current_library_dir()
        if error is not None or library_dir is None:
            self._set_status(error or "Choose a download folder first.", "error")
            wx.Bell()
            return

        project_relative = bool(
            self.project_relative_cb.GetValue() and self.project_relative_cb.IsEnabled()
        )
        overwrite = bool(self.overwrite_cb.GetValue())

        self._save_settings()
        self._last_outcome = None
        self._cancel_event = threading.Event()
        self._download_process = None
        self._set_busy(True)
        self._set_status(f"Downloading {len(ids)} part(s) - please wait...", "busy")
        self._post_log("------------------------------------------------------------", "debug")
        self._post_log(f"Starting download: {', '.join(ids)}", "info")

        self._worker = threading.Thread(
            target=self._download_worker,
            args=(
                ids,
                library_dir,
                project_relative,
                overwrite,
                self.project_dir,
                self._cancel_event,
            ),
            name="lcsc-download",
            daemon=True,
        )
        self._worker.start()

    def _download_worker(
        self,
        ids: list[str],
        library_dir: Path,
        project_relative: bool,
        overwrite: bool,
        project_dir: Path | None,
        cancel_event: threading.Event,
    ) -> None:
        out_bridge = _StreamBridge(self._post_log, "debug")
        err_bridge = _StreamBridge(self._post_log, "error")
        outcome: DownloadOutcome | None = None
        try:
            with contextlib.redirect_stdout(out_bridge), contextlib.redirect_stderr(err_bridge):
                _log.info("Library folder: %s", library_dir)
                if project_relative:
                    _log.info("3D model links: relative to project (${KIPRJMOD})")
                try:
                    outcome = run_download(
                        ids,
                        library_dir,
                        project_dir=project_dir,
                        project_relative=project_relative,
                        overwrite=overwrite,
                        cancel_event=cancel_event,
                        process_callback=self._set_download_process,
                    )
                except DownloadPreflightError as exc:
                    outcome = DownloadOutcome(
                        ids=list(ids), library_dir=library_dir, returncode=1, error=str(exc)
                    )
                except Exception as exc:  # never let the worker die silently
                    outcome = DownloadOutcome(
                        ids=list(ids),
                        library_dir=library_dir,
                        returncode=1,
                        error=f"{type(exc).__name__}: {exc}",
                    )
        except BaseException as exc:
            log_crash("Download worker failed:\n" + traceback.format_exc())
            outcome = DownloadOutcome(
                ids=list(ids),
                library_dir=library_dir,
                returncode=1,
                error=f"{type(exc).__name__}: {exc}",
            )
        finally:
            for bridge in (out_bridge, err_bridge):
                try:
                    bridge.flush()
                except Exception:
                    pass
        if outcome is None:
            outcome = DownloadOutcome(
                ids=list(ids),
                library_dir=library_dir,
                returncode=1,
                error="The download worker stopped unexpectedly.",
            )
        try:
            wx.CallAfter(self._on_download_finished, outcome)
        except Exception:
            log_crash("Could not deliver the download result:\n" + traceback.format_exc())

    def _set_download_process(self, process: subprocess.Popen[str] | None) -> None:
        self._download_process = process
        if process is not None and (self._closing or self._cancel_event.is_set()):
            self._stop_download_process(process)

    @staticmethod
    def _stop_download_process(process: subprocess.Popen[str]) -> None:
        if process.poll() is not None:
            return
        try:
            process.terminate()
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            try:
                process.kill()
                process.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                pass
        except OSError:
            pass

    def _on_download_finished(self, outcome: DownloadOutcome) -> None:
        if self._closing:
            return
        self._last_outcome = outcome
        self._set_busy(False)

        if outcome.ok:
            created = outcome.created or {}
            skipped = outcome.skipped_ids or []
            downloaded = outcome.ids or []

            self._post_log("Results per part:", "info")
            for pid in skipped:
                self._post_log(
                    f"  {pid}: already in the library - skipped, your version is kept.", "info"
                )
            for pid in downloaded:
                if pid in created:
                    sym = created[pid]
                    self._post_log(f"  {pid}: downloaded" + (f"  ->  {sym}" if sym else ""), "ok")
                else:
                    self._post_log(
                        f"  {pid}: NOT created - wrong LCSC number, or see errors above.", "error"
                    )

            missing = [pid for pid in downloaded if pid not in created]
            if downloaded and not created:
                self._post_log(
                    "Download finished but I could not confirm individual parts from the "
                    "tool output - please check the library folder.",
                    "warn",
                )
            elif missing:
                self._post_log(f"{len(missing)} of {len(downloaded)} part(s) were not created.", "warn")

            summary = collect_output_summary(outcome.library_dir)
            if summary:
                self._post_log("Library files in the destination folder:", "info")
                for label, path, count in summary:
                    if count is None:
                        self._post_log(f"  {label}: {path}", "info")
                    else:
                        unit = "file" if count == 1 else "files"
                        self._post_log(f"  {label}: {path} ({count} {unit})", "info")
            elif not skipped:
                self._post_log(
                    "easyeda2kicad reported success but no library files were found "
                    "in the destination folder. Check the messages above.",
                    "warn",
                )

            # Keep the project portable (only when new files were written).
            if created:
                port_msgs, port_level = make_project_portable(
                    outcome.library_dir,
                    self.project_dir,
                    project_relative_3d=bool(self.project_relative_cb.GetValue()),
                )
                for m in port_msgs:
                    self._post_log(m, port_level)
                if port_level == "info":
                    self._post_log(
                        "If KiCad does not show the 'easyeda' library yet, restart KiCad "
                        "(or reopen the project) to load the library tables.",
                        "debug",
                    )

            if not downloaded and skipped:
                self._set_status(
                    f"All {len(skipped)} part(s) already in the library - nothing was downloaded.",
                    "ok",
                )
            elif missing:
                self._set_status(
                    f"Finished with warnings: {len(missing)} of {len(downloaded)} part(s) failed.",
                    "warn",
                )
            else:
                self._set_status(
                    f"Done - {len(created)} part(s) downloaded to {outcome.library_dir}", "ok"
                )
        else:
            if outcome.error:
                self._post_log(f"Download failed: {outcome.error}", "error")
            elif outcome.returncode != 0:
                self._post_log(
                    f"easyeda2kicad finished with exit code {outcome.returncode}. "
                    "Check the messages above.",
                    "error",
                )
            else:
                self._post_log("Download finished with errors. Check the messages above.", "error")

            created = outcome.created or {}
            skipped = outcome.skipped_ids or []
            attempted = outcome.ids or []
            failed = [pid for pid in attempted if pid not in created]

            if skipped or attempted:
                self._post_log("Results per part:", "info")
                for pid in skipped:
                    self._post_log(f"  {pid}: already in the library - skipped.", "info")
                for pid in attempted:
                    if pid in created:
                        name = created[pid]
                        suffix = f"  ->  {name}" if name else ""
                        self._post_log(f"  {pid}: downloaded{suffix}", "ok")
                    else:
                        self._post_log(f"  {pid}: failed or not confirmed; see output above.", "error")

            if created:
                port_msgs, port_level = make_project_portable(
                    outcome.library_dir,
                    self.project_dir,
                    project_relative_3d=bool(self.project_relative_cb.GetValue()),
                )
                for message in port_msgs:
                    self._post_log(message, port_level)

            if failed:
                if created:
                    self._set_status(
                        f"Finished with warnings: {len(created)} downloaded, "
                        f"{len(failed)} failed or unconfirmed.",
                        "warn",
                    )
                else:
                    self._set_status(
                        f"Download failed for {len(failed)} part(s). See the activity log.",
                        "error",
                    )
            elif created:
                self._set_status(
                    f"Finished with warnings: {len(created)} part(s) downloaded.", "warn"
                )
            else:
                self._set_status("Download failed - see the activity log for details.", "error")

        self._save_settings()
        self._refresh_ui()
        if self._kicad_gone:
            self.Close()

    def _on_preview(self, event: wx.CommandEvent | None = None) -> None:
        if self._busy:
            return
        ids, invalid = parse_lcsc_ids(self.id_input.GetValue())
        self._ids_valid = bool(ids) and not invalid
        if not self._ids_valid:
            self._refresh_ui()
            if invalid:
                message = (
                    f"Invalid LCSC ID(s): {', '.join(invalid)}. "
                    "Use the letter C followed by digits, e.g. C2040."
                )
            else:
                message = "Enter at least one LCSC ID first (e.g. C2040)."
            self._set_status(message, "error")
            wx.Bell()
            self.id_input.SetFocus()
            return
        part_id = ids[0]
        self._cancel_event = threading.Event()
        self._download_process = None
        self._set_busy(True, "preview")
        self._set_status(f"Loading preview for {part_id} - please wait...", "busy")
        ignored = len(ids) - 1
        suffix = f" (preview shows the first part; {ignored} more ignored)" if ignored else ""
        self._post_log(f"Loading preview: {part_id}{suffix}", "info")
        self._worker = threading.Thread(
            target=self._preview_worker,
            args=(part_id, self._cancel_event),
            name="lcsc-preview",
            daemon=True,
        )
        self._worker.start()

    def _preview_worker(self, part_id: str, cancel_event: threading.Event) -> None:
        preview: PartPreview | None = None
        error: str | None = None
        try:
            preview = fetch_part_preview(
                part_id,
                cancel_event=cancel_event,
                process_callback=self._set_download_process,
            )
        except Exception as exc:
            error = str(exc) or f"{type(exc).__name__}: preview failed."
        try:
            wx.CallAfter(self._on_preview_finished, part_id, preview, error)
        except Exception:
            log_crash("Could not deliver the preview result:\n" + traceback.format_exc())

    def _on_preview_finished(
        self, part_id: str, preview: PartPreview | None, error: str | None
    ) -> None:
        if self._closing:
            return
        self._download_process = None
        self._set_busy(False)
        if preview is None:
            message = error or "The preview could not be loaded."
            self._post_log(f"Preview failed for {part_id}: {message}", "error")
            self._set_status(f"Preview failed for {part_id}. See the activity log.", "error")
            if self._kicad_gone:
                self.Close()
            return
        self._post_log(
            f"Preview ready: {part_id} -> {preview.symbol_name} / {preview.footprint_name}",
            "ok",
        )
        self._set_status(f"Preview: {part_id} - {preview.symbol_name}", "ok")
        if self._kicad_gone:
            self.Close()
            return
        self._show_preview(preview)

    def _show_preview(self, preview: PartPreview) -> None:
        dialog = PreviewDialog(self, preview)
        self._modal_open = True
        download_requested = False
        self._preview_dialog = dialog
        try:
            dialog.ShowModal()
            download_requested = bool(dialog.download_requested)
        finally:
            self._preview_dialog = None
            self._modal_open = False
            try:
                dialog.Destroy()
            except Exception:
                pass
            if self._kicad_gone:
                wx.CallAfter(self.Close)
        if download_requested and not self._kicad_gone and not self._closing:
            wx.CallAfter(self._on_download)

    def _on_pulse(self, event: wx.TimerEvent) -> None:
        if self._busy:
            self.gauge.Pulse()

    def _on_clear_log(self, event: wx.CommandEvent) -> None:
        if self._busy:
            return
        self.log.Clear()

    def _on_open_folder(self, event: wx.CommandEvent) -> None:
        library_dir, error = self._current_library_dir()
        if library_dir is None or not library_dir.is_dir():
            self._set_status(error or "The destination folder does not exist yet.", "warn")
            return
        try:
            if sys.platform == "win32":
                os.startfile(str(library_dir))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(library_dir)])
            else:
                subprocess.Popen(["xdg-open", str(library_dir)])
            self._set_status(f"Opened {library_dir}", "ok")
        except Exception as exc:
            self._post_log(f"Could not open folder {library_dir}: {exc}", "error")
            self._set_status("Could not open the destination folder.", "error")

    def _on_close_button(self, event: wx.CommandEvent) -> None:
        self.Close()

    def _on_char_hook(self, event: wx.KeyEvent) -> None:
        if event.GetKeyCode() == wx.WXK_ESCAPE:
            self.Close()
            return
        event.Skip()

    def _on_close(self, event: wx.CloseEvent) -> None:
        if self._busy:
            # Let the user stop the download instead of blocking the window
            # from closing while a network request is unresponsive.
            if self._busy_kind == "preview":
                message = (
                    "A preview is still loading.\n\n"
                    "If you close now it will be cancelled.\n\n"
                    "Close anyway?"
                )
                aborted = "Preview cancelled by user (window closed)."
            else:
                message = (
                    "A download is still running.\n\n"
                    "If you close now it will be aborted, and a file that is being "
                    "written at this very moment may be left incomplete.\n\n"
                    "Close anyway?"
                )
                aborted = "Download aborted by user (window closed)."
            answer = wx.MessageBox(
                message,
                PLUGIN_NAME,
                wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING,
                self,
            )
            if answer != wx.YES:
                if event.CanVeto():
                    event.Veto()
                return
            self._cancel_event.set()
            process = self._download_process
            if process is not None:
                self._stop_download_process(process)
            self._append_log_ui(aborted, "warn")
        self._save_settings()
        self._cleanup()
        if self.IsModal():
            self.EndModal(wx.ID_CLOSE)
        else:
            self.Destroy()

    def _cleanup(self) -> None:
        self._closing = True
        if self._monitor is not None:
            self._monitor.stop()
        try:
            self._pulse_timer.Stop()
        except Exception:
            pass
        try:
            logging.getLogger().removeHandler(self._log_handler)
        except Exception:
            pass


# Entry point
def main(argv: list[str] | None = None) -> int:
    # Must be the very first thing: KiCad does not drain our stdout/stderr
    # pipes until this process exits, so any write to them can deadlock the UI.
    install_stream_guards()

    if sys.platform == "win32":
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(PLUGIN_IDENTIFIER)
        except Exception:
            pass

    try:
        app = wx.App(False)
    except Exception:
        log_crash("Could not create the wx application:\n" + traceback.format_exc())
        return 1
    app.SetAppName(PLUGIN_NAME)

    instance_lock = PluginInstanceLock()
    try:
        if not instance_lock.acquire():
            wx.MessageBox(
                "The LCSC window is already open. Close it before starting another one.",
                PLUGIN_NAME,
                wx.OK | wx.ICON_INFORMATION,
            )
            return 0

        try:
            kicad: Any = None
            kicad_caption = "KiCad IPC offline"
            try:
                socket_path = os.environ.get("KICAD_API_SOCKET")
                api_token = os.environ.get("KICAD_API_TOKEN")
                if not socket_path or not api_token:
                    raise RuntimeError(
                        "KiCad did not provide KICAD_API_SOCKET and KICAD_API_TOKEN. "
                        "Launch this action from the PCB or Schematic Editor with the KiCad API enabled."
                    )

                from kipy import KiCad  # imported lazily so custom-folder mode can still start

                kicad = KiCad(socket_path=socket_path, kicad_token=api_token)
                ctx = query_board_context(kicad)
                if ctx.error is None:
                    kicad_caption = "KiCad IPC connected"
                else:
                    kicad = None
            except Exception as exc:
                kicad = None
                ctx = BoardContext(error=str(exc) or type(exc).__name__)

            settings_store = SettingsStore.for_kicad(kicad)
            dialog = MainDialog(
                None,
                kicad=kicad,
                ctx=ctx,
                kicad_caption=kicad_caption,
                settings_store=settings_store,
            )
            dialog.CentreOnScreen()
            try:
                dialog.ShowModal()
            except Exception:
                log_crash("Unhandled exception in the dialog loop:\n" + traceback.format_exc())
                return 1
            finally:
                try:
                    dialog.Destroy()
                except Exception:
                    pass
            return 0
        except Exception:
            log_crash("Unhandled exception while starting the plugin:\n" + traceback.format_exc())
            return 1
    except Exception as exc:
        log_crash("Could not acquire the LCSC instance lock:\n" + traceback.format_exc())
        wx.MessageBox(
            f"Could not start LCSC because its instance lock failed: {exc}",
            PLUGIN_NAME,
            wx.OK | wx.ICON_ERROR,
        )
        return 1
    finally:
        instance_lock.release()
