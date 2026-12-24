from __future__ import annotations

import colorsys
import os
import sys
from pathlib import Path

import wx

from .bootstrap import log_crash


def _flag_path() -> Path:
    base = os.environ.get("APPDATA") or os.environ.get("XDG_CONFIG_HOME")
    root = Path(base) if base else Path.home() / ".config"
    return root / "lcsc-parts" / "dark-theme"


def dark_requested() -> bool:
    return _flag_path().is_file()


def set_dark_requested(dark: bool) -> None:
    path = _flag_path()
    try:
        if dark:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        else:
            path.unlink(missing_ok=True)
    except OSError as exc:
        log_crash(f"Could not save the theme choice: {exc}")


def prepare() -> None:
    if sys.platform.startswith("linux") and dark_requested():
        os.environ["GTK_THEME"] = "Adwaita:dark"


def apply(app: wx.App) -> None:
    if sys.platform.startswith("linux"):
        return
    dark = dark_requested()
    try:
        mode = wx.App.Appearance.Dark if dark else wx.App.Appearance.Light
        result = app.SetAppearance(mode)
        if dark and result != wx.App.AppearanceResult.Ok:
            forced = sys.platform == "win32" and app.MSWEnableDarkMode(wx.App.DarkMode_Always)
            log_crash(f"Theme: SetAppearance returned {result}, forced dark mode: {forced}")
    except Exception as exc:
        log_crash(f"Could not apply the theme: {exc}")


def system(colour: int) -> str:
    return wx.SystemSettings.GetColour(colour).GetAsString(wx.C2S_HTML_SYNTAX)


def is_dark() -> bool:
    return wx.SystemSettings.GetColour(wx.SYS_COLOUR_WINDOW).GetLuminance() < 0.5


def status_colours() -> dict[str, str]:
    if is_dark():
        return {"ok": "#6ccb8f", "warn": "#f0b45a", "error": "#ff8a80", "busy": "#6cb8ff"}
    return {"ok": "#047857", "warn": "#9a5b00", "error": "#b91c1c", "busy": "#1d4ed8"}


def canvas_colour(hex_string: str) -> str:
    if not is_dark():
        return hex_string
    colour = wx.Colour(hex_string)
    h, l, s = colorsys.rgb_to_hls(colour.Red() / 255, colour.Green() / 255, colour.Blue() / 255)
    r, g, b = colorsys.hls_to_rgb(h, 0.12 + (1 - l) * 0.75, s * (0.3 if l > 0.75 else 0.8))
    return f"#{int(r * 255):02x}{int(g * 255):02x}{int(b * 255):02x}"
