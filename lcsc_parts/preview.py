"""2D part preview: fetch a part into a temporary folder, parse the generated
KiCad symbol and footprint, and build wx-independent drawing scenes.

Nothing in this module writes to the library destination, the part index, the
project library tables or the plugin settings.
"""
from __future__ import annotations

import logging
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .project_libs import _parse, _tokenize

_log = logging.getLogger("lcsc_parts")

_LCSC_ID_RE = re.compile(r"^[Cc]\d{1,10}$")

# Symbol colours (KiCad's classic schematic palette, tuned for a light canvas)
SYMBOL_BG = "#F7F5EE"
SYMBOL_LINE = "#840000"
SYMBOL_FILL = "#FFF3C2"
SYMBOL_TEXT = "#0000C2"
SYMBOL_PROPERTY = "#006464"
SYMBOL_FIELD = "#840084"
PIN_NAME = "#006464"
PIN_NUMBER = "#A90000"
PIN_LINE = "#840000"
SYMBOL_DEFAULT_WIDTH = 0.254
PIN_DEFAULT_WIDTH = 0.1524

# Footprint colours (muted KiCad-like layers, readable on white)
FOOTPRINT_BG = "#FFFFFF"
_FOOTPRINT_LAYER_COLOURS = {
    "F.SilkS": "#0F172A",
    "B.SilkS": "#1E3A8A",
    "F.Fab": "#B45309",
    "B.Fab": "#6D28D9",
    "F.CrtYd": "#94A3B8",
    "B.CrtYd": "#7C8EA6",
    "F.Mask": "#7E22CE",
    "B.Mask": "#6D28D9",
    "F.Paste": "#64748B",
    "B.Paste": "#475569",
    "F.Adhes": "#A16207",
    "B.Adhes": "#A16207",
    "Edge.Cuts": "#0F766E",
    "Margin": "#A855F7",
    "Cmts.User": "#2563EB",
    "Dwgs.User": "#475569",
    "Eco1.User": "#0D9488",
    "Eco2.User": "#64748B",
    "User.1": "#2563EB",
    "User.2": "#0D9488",
    "User.3": "#B45309",
    "User.4": "#64748B",
    "User.5": "#7E22CE",
    "User.6": "#B91C1C",
    "User.7": "#0F766E",
    "User.8": "#475569",
    "User.9": "#6D28D9",
}
_FOOTPRINT_DEFAULT_LAYER_COLOUR = "#475569"
_PAD_STYLES = {
    "F.Cu": ("#B91C1C", "#F2B8B8"),
    "B.Cu": ("#1D4ED8", "#BFD3F7"),
    "F.Mask": ("#7E22CE", "#E9D5FF"),
    "B.Mask": ("#6D28D9", "#EDE9FE"),
    "F.Paste": ("#64748B", "#D7DEE8"),
    "B.Paste": ("#475569", "#CBD5E1"),
}
_HOLE_PLATED = "#7F1D1D"
_HOLE_NPTH = "#334155"


class PreviewError(RuntimeError):
    """Preview data could not be fetched or read (shown to the user)."""


# Drawing primitives. Coordinates are millimetres with the Y axis pointing
# down (screen orientation); angles are degrees counter-clockwise on screen.
@dataclass(frozen=True)
class LineItem:
    x1: float
    y1: float
    x2: float
    y2: float
    width: float
    colour: str


@dataclass(frozen=True)
class PolyItem:
    points: tuple[tuple[float, float], ...]
    closed: bool
    width: float
    colour: str
    fill: str | None = None


@dataclass(frozen=True)
class CircleItem:
    cx: float
    cy: float
    r: float
    width: float
    colour: str
    fill: str | None = None


@dataclass(frozen=True)
class TextItem:
    x: float
    y: float
    text: str
    size: float
    colour: str
    h_align: str = "center"  # left | center | right
    v_align: str = "center"  # top | center | bottom
    angle: float = 0.0       # degrees counter-clockwise on screen
    bold: bool = False


SceneItem = LineItem | PolyItem | CircleItem | TextItem


@dataclass
class Scene:
    items: list[SceneItem]
    background: str
    empty_message: str
    bounds: tuple[float, float, float, float]


@dataclass
class PartPreview:
    lcsc_id: str
    symbol_name: str
    footprint_name: str
    description: str
    pin_count: int
    pad_count: int
    symbol: Scene
    footprint: Scene
    warnings: list[str] = field(default_factory=list)
    has_model: bool = False
    #: (label, scene) for every unit of a multi-unit symbol; empty otherwise.
    symbol_units: list[tuple[str, Scene]] = field(default_factory=list)


# S-expression helpers
def _is_node(value: object, head: str | None = None) -> bool:
    if not isinstance(value, list) or not value or not isinstance(value[0], str):
        return False
    return head is None or value[0] == head


def _child(node: object, head: str):
    if not isinstance(node, list):
        return None
    for item in node[1:]:
        if _is_node(item, head):
            return item
    return None


def _children(node: object, *heads: str) -> list:
    if not isinstance(node, list):
        return []
    return [
        item
        for item in node[1:]
        if _is_node(item) and (not heads or item[0] in heads)
    ]


def _atom(node: object, index: int, default: str | None = None) -> str | None:
    if not isinstance(node, list) or index >= len(node):
        return default
    value = node[index]
    return value if isinstance(value, str) else default


def _float(node: object, index: int, default: float = 0.0) -> float:
    value = _atom(node, index)
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _flag(node: object, word: str = "hide") -> bool:
    """KiCad flag inside a node: bare ``word`` atom or ``(word yes)``."""
    if not isinstance(node, list):
        return False
    for item in node[1:]:
        if isinstance(item, str) and item.lower() == word:
            return True
        if _is_node(item, word):
            if len(item) < 2 or str(item[1]).lower() not in ("no", "false"):
                return True
    return False


def _warn(warnings: list[str], message: str) -> None:
    if message not in warnings:
        warnings.append(message)


# Geometry helpers
def _rotate(x: float, y: float, angle_deg: float) -> tuple[float, float]:
    if not angle_deg:
        return x, y
    rad = math.radians(angle_deg)
    c, s = math.cos(rad), math.sin(rad)
    return x * c - y * s, x * s + y * c


def _rect_points(cx: float, cy: float, w: float, h: float, angle: float = 0.0):
    hw, hh = abs(w) / 2.0, abs(h) / 2.0
    local = [(-hw, -hh), (hw, -hh), (hw, hh), (-hw, hh)]
    return tuple((cx + rx, cy + ry) for rx, ry in (_rotate(px, py, angle) for px, py in local))


def _arc_points(cx: float, cy: float, r: float, start_deg: float, end_deg: float, steps: int = 10):
    return [
        (
            cx + r * math.cos(math.radians(start_deg + (end_deg - start_deg) * i / steps)),
            cy + r * math.sin(math.radians(start_deg + (end_deg - start_deg) * i / steps)),
        )
        for i in range(steps + 1)
    ]


def _roundrect_points(cx: float, cy: float, w: float, h: float, radius: float, angle: float):
    hw, hh = abs(w) / 2.0, abs(h) / 2.0
    r = max(0.0, min(radius, hw, hh))
    if r <= 1e-6:
        return _rect_points(cx, cy, w, h, angle)
    local: list[tuple[float, float]] = []
    corners = (
        (-hw + r, -hh + r, 180.0, 270.0),
        (hw - r, -hh + r, 270.0, 360.0),
        (hw - r, hh - r, 0.0, 90.0),
        (-hw + r, hh - r, 90.0, 180.0),
    )
    for ox, oy, a0, a1 in corners:
        local.extend(_arc_points(ox, oy, r, a0, a1, 8))
    return tuple((cx + rx, cy + ry) for rx, ry in (_rotate(px, py, angle) for px, py in local))


def _oval_points(cx: float, cy: float, w: float, h: float, angle: float):
    w, h = abs(w), abs(h)
    local: list[tuple[float, float]] = []
    steps = 16
    if w >= h:
        r = h / 2.0
        straight = max(0.0, w / 2.0 - r)
        local.extend(_arc_points(straight, 0.0, r, -90.0, 90.0, steps))
        local.extend(_arc_points(-straight, 0.0, r, 90.0, 270.0, steps))
    else:
        r = w / 2.0
        straight = max(0.0, h / 2.0 - r)
        local.extend(_arc_points(0.0, -straight, r, 180.0, 360.0, steps))
        local.extend(_arc_points(0.0, straight, r, 0.0, 180.0, steps))
    return tuple((cx + rx, cy + ry) for rx, ry in (_rotate(px, py, angle) for px, py in local))


def _arc_points_3p(start, mid, end, steps: int = 24) -> list[tuple[float, float]]:
    """Sample the circular arc from *start* to *end* passing through *mid*."""
    x1, y1 = start
    x2, y2 = mid
    x3, y3 = end
    d = 2.0 * (x1 * (y2 - y3) + x2 * (y3 - y1) + x3 * (y1 - y2))
    if abs(d) < 1e-9:
        return [start, mid, end]
    s1, s2, s3 = x1 * x1 + y1 * y1, x2 * x2 + y2 * y2, x3 * x3 + y3 * y3
    ux = (s1 * (y2 - y3) + s2 * (y3 - y1) + s3 * (y1 - y2)) / d
    uy = (s1 * (x3 - x2) + s2 * (x1 - x3) + s3 * (x2 - x1)) / d
    r = math.hypot(x1 - ux, y1 - uy)
    if r < 1e-9:
        return [start, mid, end]
    a1 = math.atan2(y1 - uy, x1 - ux)
    a2 = math.atan2(y2 - uy, x2 - ux)
    a3 = math.atan2(y3 - uy, x3 - ux)
    two_pi = 2.0 * math.pi
    ccw = (a3 - a1) % two_pi
    mid_ccw = (a2 - a1) % two_pi
    sweep = ccw if mid_ccw <= ccw + 1e-9 else ccw - two_pi
    count = max(4, min(72, int(abs(sweep) / (math.pi / 24.0)) + 2))
    return [
        (ux + r * math.cos(a1 + sweep * i / count), uy + r * math.sin(a1 + sweep * i / count))
        for i in range(count + 1)
    ]


def _legacy_arc_points(center, point, angle_deg: float) -> list[tuple[float, float]]:
    """KiCad legacy arc: centre, start point and sweep angle in file coordinates."""
    cx, cy = center
    px, py = point
    dx, dy = px - cx, py - cy
    sweep = math.radians(angle_deg)
    count = max(4, min(72, int(abs(sweep) / (math.pi / 24.0)) + 2))
    points = []
    for i in range(count + 1):
        a = sweep * i / count
        c, s = math.cos(a), math.sin(a)
        points.append((cx + dx * c - dy * s, cy + dx * s + dy * c))
    return points


def _bezier_points(points: list[tuple[float, float]], steps: int = 24) -> list[tuple[float, float]]:
    if len(points) != 4:
        return points
    p0, p1, p2, p3 = points
    result = []
    for i in range(steps + 1):
        t = i / steps
        u = 1.0 - t
        result.append(
            (
                u * u * u * p0[0] + 3 * u * u * t * p1[0] + 3 * u * t * t * p2[0] + t * t * t * p3[0],
                u * u * u * p0[1] + 3 * u * u * t * p1[1] + 3 * u * t * t * p2[1] + t * t * t * p3[1],
            )
        )
    return result


# Text effects
@dataclass
class _TextStyle:
    size: float = 1.27
    bold: bool = False
    hidden: bool = False
    h_align: str = "center"
    v_align: str = "center"


def _text_style(effects: object, default_size: float = 1.27) -> _TextStyle:
    style = _TextStyle(size=default_size)
    if effects is None:
        return style
    style.hidden = _flag(effects, "hide")
    font = _child(effects, "font")
    if font is not None:
        style.bold = _flag(font, "bold")
        size_node = _child(font, "size")
        if size_node is not None:
            size = _float(size_node, 1, default_size)
            if size > 0:
                style.size = size
    justify = _child(effects, "justify")
    if justify is not None:
        words = [str(x).lower() for x in justify[1:] if isinstance(x, str)]
        if "left" in words:
            style.h_align = "left"
        elif "right" in words:
            style.h_align = "right"
        if "top" in words:
            style.v_align = "top"
        elif "bottom" in words:
            style.v_align = "bottom"
    return style


def _node_hidden(node: object) -> bool:
    """Hidden flag stored in ``(effects ... hide)`` or a ``(hide yes)`` child."""
    if not isinstance(node, list):
        return False
    effects = _child(node, "effects")
    if effects is not None and _flag(effects, "hide"):
        return True
    for item in node[1:]:
        if _is_node(item, "hide"):
            if len(item) < 2 or str(item[1]).lower() not in ("no", "false"):
                return True
    return False


def _shape_width(node: object, default: float) -> float:
    stroke = _child(node, "stroke")
    if stroke is not None:
        width_node = _child(stroke, "width")
        if width_node is not None:
            width = _float(width_node, 1, 0.0)
            if width > 0:
                return width
        if _atom(stroke, 1) is not None:  # (stroke 0.15) variant
            width = _float(stroke, 1, 0.0)
            if width > 0:
                return width
    width_node = _child(node, "width")
    if width_node is not None:
        width = _float(width_node, 1, 0.0)
        if width > 0:
            return width
    return default


# Bounds
def _text_half_extents(item: TextItem) -> tuple[float, float]:
    lines = item.text.splitlines() or [item.text]
    width = max((len(line) for line in lines), default=0) * item.size * 0.62
    height = max(1, len(lines)) * item.size * 1.15
    return width, height


def _compute_bounds(items: list[SceneItem]) -> tuple[float, float, float, float]:
    xs: list[float] = []
    ys: list[float] = []
    for item in items:
        if isinstance(item, LineItem):
            half = max(item.width, 0.0) / 2.0
            xs.extend((item.x1 - half, item.x1 + half, item.x2 - half, item.x2 + half))
            ys.extend((item.y1 - half, item.y1 + half, item.y2 - half, item.y2 + half))
        elif isinstance(item, PolyItem):
            half = max(item.width, 0.0) / 2.0
            for x, y in item.points:
                xs.extend((x - half, x + half))
                ys.extend((y - half, y + half))
        elif isinstance(item, CircleItem):
            rr = abs(item.r) + max(item.width, 0.0) / 2.0
            xs.extend((item.cx - rr, item.cx + rr))
            ys.extend((item.cy - rr, item.cy + rr))
        elif isinstance(item, TextItem):
            width, height = _text_half_extents(item)
            if item.h_align == "left":
                lx0, lx1 = 0.0, width
            elif item.h_align == "right":
                lx0, lx1 = -width, 0.0
            else:
                lx0, lx1 = -width / 2.0, width / 2.0
            if item.v_align == "top":
                ly0, ly1 = 0.0, height
            elif item.v_align == "bottom":
                ly0, ly1 = -height, 0.0
            else:
                ly0, ly1 = -height / 2.0, height / 2.0
            rad = math.radians(item.angle)
            c, s = math.cos(rad), math.sin(rad)
            for lx in (lx0, lx1):
                for ly in (ly0, ly1):
                    # visual counter-clockwise rotation on a Y-down canvas
                    xs.append(item.x + lx * c + ly * s)
                    ys.append(item.y - lx * s + ly * c)
    if not xs:
        return (-5.0, -5.0, 5.0, 5.0)
    return (min(xs), min(ys), max(xs), max(ys))


def _make_scene(items: list[SceneItem], background: str, empty_message: str) -> Scene:
    return Scene(
        items=items,
        background=background,
        empty_message=empty_message,
        bounds=_compute_bounds(items),
    )


# Symbol (schematic) parsing. KiCad symbol files use Y pointing up; all
# coordinates are converted to Y-down scene coordinates here.
def _symbol_properties(symbol_node: list) -> dict[str, str]:
    props: dict[str, str] = {}
    for prop in _children(symbol_node, "property"):
        name = _atom(prop, 1)
        value = _atom(prop, 2)
        if name is not None:
            props[name] = value if value is not None else ""
    return props


def _symbol_fill(node: object) -> str | None:
    fill = _child(node, "fill")
    if fill is None:
        return None
    value_node = _child(fill, "type")
    if value_node is not None:
        kind = (_atom(value_node, 1, "none") or "none").lower()
    else:
        kind = (_atom(fill, 1, "none") or "none").lower()
    if kind == "background":
        return SYMBOL_FILL
    if kind == "outline":
        return SYMBOL_LINE
    if kind in ("color", "colour"):
        return SYMBOL_FILL
    return None


def _symbol_pts(pts_node: object) -> list[tuple[float, float]]:
    return [
        (_float(xy, 1), -_float(xy, 2))
        for xy in _children(pts_node, "xy")
    ]


def _symbol_graphic_items(node, items: list[SceneItem], warnings: list[str]) -> None:
    head = _atom(node, 0)
    width = _shape_width(node, SYMBOL_DEFAULT_WIDTH)
    fill = _symbol_fill(node)
    if head == "rectangle":
        start = _child(node, "start")
        end = _child(node, "end")
        if start is None or end is None:
            return
        x1, y1 = _float(start, 1), -_float(start, 2)
        x2, y2 = _float(end, 1), -_float(end, 2)
        x0, x3 = sorted((x1, x2))
        y0, y3 = sorted((y1, y2))
        points = ((x0, y0), (x3, y0), (x3, y3), (x0, y3))
        items.append(PolyItem(points, True, width, SYMBOL_LINE, fill))
    elif head == "polyline":
        points = _symbol_pts(_child(node, "pts"))
        if len(points) >= 2:
            use_fill = fill if len(points) >= 3 else None
            items.append(PolyItem(tuple(points), use_fill is not None, width, SYMBOL_LINE, use_fill))
    elif head == "bezier":
        points = _symbol_pts(_child(node, "pts"))
        points = _bezier_points(points)
        if len(points) >= 2:
            items.append(PolyItem(tuple(points), False, width, SYMBOL_LINE, None))
    elif head == "circle":
        center = _child(node, "center")
        radius = _child(node, "radius")
        if center is None or radius is None:
            return
        r = _float(radius, 1, 0.0)
        if r <= 0:
            return
        items.append(
            CircleItem(_float(center, 1), -_float(center, 2), r, width, SYMBOL_LINE, fill)
        )
    elif head == "arc":
        start = _child(node, "start")
        mid = _child(node, "mid")
        end = _child(node, "end")
        if start is None or end is None:
            return
        sx, sy = _float(start, 1), -_float(start, 2)
        ex, ey = _float(end, 1), -_float(end, 2)
        if mid is not None:
            mx, my = _float(mid, 1), -_float(mid, 2)
            points = _arc_points_3p((sx, sy), (mx, my), (ex, ey))
        else:
            angle = _child(node, "angle")
            if angle is None:
                return
            points = _legacy_arc_points((sx, sy), (ex, ey), _float(angle, 1, 0.0))
        use_fill = fill if len(points) >= 3 else None
        items.append(PolyItem(tuple(points), False, width, SYMBOL_LINE, use_fill))
    elif head == "text":
        text = (_atom(node, 1) or "").replace("\n", " ")
        at = _child(node, "at")
        if not text.strip() or at is None or _node_hidden(node):
            return
        style = _text_style(_child(node, "effects"))
        if style.hidden:
            return
        items.append(
            TextItem(
                _float(at, 1),
                -_float(at, 2),
                text,
                style.size,
                SYMBOL_TEXT,
                style.h_align,
                style.v_align,
                _float(at, 3, 0.0),
                style.bold,
            )
        )
    elif head in ("image", "bitmap"):
        _warn(warnings, f"Symbol item '{head}' is not shown in the preview.")
    elif isinstance(head, str):
        _warn(warnings, f"Symbol item '{head}' is not shown in the preview.")


def _symbol_pin_items(
    node: list,
    show_names: bool,
    show_numbers: bool,
    name_offset: float,
) -> tuple[list[SceneItem], bool]:
    at = _child(node, "at")
    if at is None:
        return [], False
    x = _float(at, 1)
    y = -_float(at, 2)
    angle = _float(at, 3, 0.0)
    length_node = _child(node, "length")
    length = _float(length_node, 1, 0.0)
    name_node = _child(node, "name")
    number_node = _child(node, "number")
    name = (_atom(name_node, 1) or "") if name_node is not None else ""
    number = (_atom(number_node, 1) or "") if number_node is not None else ""
    name_style = _text_style(
        _child(name_node, "effects") if name_node is not None else None
    )
    number_style = _text_style(
        _child(number_node, "effects") if number_node is not None else None
    )
    if _node_hidden(node) or _flag(node, "hide"):
        return [], True

    rad = math.radians(angle)
    dx = math.cos(rad)
    dy = -math.sin(rad)  # KiCad pin angles are counter-clockwise in Y-up space
    x0, y0 = x, y
    x1, y1 = x + dx * length, y + dy * length
    items: list[SceneItem] = [LineItem(x0, y0, x1, y1, PIN_DEFAULT_WIDTH, PIN_LINE)]

    graphic_style = (_atom(node, 2, "line") or "line").lower()
    if graphic_style in ("inverted", "inverted_clock"):
        items.append(CircleItem(x1, y1, 0.45, PIN_DEFAULT_WIDTH, PIN_LINE, SYMBOL_BG))

    horizontal = abs(dx) >= abs(dy)
    if show_numbers and number.strip() and not number_style.hidden and number_style.size > 0:
        gap = max(0.12, number_style.size * 0.12)
        mx, my = (x0 + x1) / 2.0, (y0 + y1) / 2.0
        if horizontal:
            items.append(
                TextItem(
                    mx, my - gap, number, number_style.size, PIN_NUMBER,
                    "center", "bottom", 0.0, number_style.bold,
                )
            )
        else:
            items.append(
                TextItem(
                    mx - gap, my, number, number_style.size, PIN_NUMBER,
                    "center", "bottom", 90.0, number_style.bold,
                )
            )
    if show_names and name.strip() and not name_style.hidden and name_style.size > 0:
        gap = max(0.0, name_offset)
        if horizontal:
            if dx >= 0:
                tx, h_align = x1 + gap, "left"
            else:
                tx, h_align = x1 - gap, "right"
            items.append(
                TextItem(
                    tx, y1, name, name_style.size, PIN_NAME,
                    h_align, "center", 0.0, name_style.bold,
                )
            )
        else:
            if dy >= 0:
                ty, h_align = y1 + gap, "right"
            else:
                ty, h_align = y1 - gap, "left"
            items.append(
                TextItem(
                    x1, ty, name, name_style.size, PIN_NAME,
                    h_align, "center", 90.0, name_style.bold,
                )
            )
    return items, True


def _choose_symbol(symbols: list, lcsc_id: str | None = None):
    if not symbols:
        return None
    if lcsc_id:
        wanted = lcsc_id.upper()
        for symbol in symbols:
            props = _symbol_properties(symbol)
            for key, value in props.items():
                if key.lower().replace(" ", "") in ("lcscpart", "lcsc#", "lcsc") and value.upper() == wanted:
                    return symbol
    return symbols[0]


def _unit_and_style(unit_node: list) -> tuple[int, int] | None:
    """(unit, body style) from a child symbol named ``<name>_<unit>_<style>``."""
    parts = (_atom(unit_node, 1) or "").rsplit("_", 2)
    if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
        return int(parts[1]), int(parts[2])
    return None


def _unit_numbers(symbol_node: list) -> list[int]:
    numbers = set()
    for child in _children(symbol_node, "symbol"):
        found = _unit_and_style(child)
        if found and found[0] > 0:
            numbers.add(found[0])
    return sorted(numbers)


def _unit_label(number: int) -> str:
    """KiCad style unit letters: A, B, ..., Z, AA, AB, ..."""
    label = ""
    while number > 0:
        number, rest = divmod(number - 1, 26)
        label = chr(ord("A") + rest) + label
    return label


def parse_symbol_scene(
    symbol_node: list, warnings: list[str], unit_number: int | None = None
) -> tuple[Scene, dict[str, str], int]:
    """Scene of one unit (the first by default) plus the items common to all."""
    items: list[SceneItem] = []
    props = _symbol_properties(symbol_node)

    pin_names = _child(symbol_node, "pin_names")
    show_names = pin_names is None or not _flag(pin_names, "hide")
    name_offset = 0.508
    if pin_names is not None:
        offset_node = _child(pin_names, "offset")
        if offset_node is not None:
            name_offset = _float(offset_node, 1, name_offset)
    pin_numbers = _child(symbol_node, "pin_numbers")
    show_numbers = pin_numbers is None or not _flag(pin_numbers, "hide")

    base_name = _atom(symbol_node, 1) or ""
    unit_nodes = _children(symbol_node, "symbol")
    if unit_number is None:
        numbers = _unit_numbers(symbol_node)
        unit_number = numbers[0] if numbers else 1
    selected = []
    for unit in unit_nodes:
        found = _unit_and_style(unit)
        # Unit 0 and style 0 are shared; alternate body styles are not drawn.
        if found is None or (found[0] in (0, unit_number) and found[1] in (0, 1)):
            selected.append(unit)
    if not selected and base_name:
        selected = [symbol_node]

    pin_count = 0
    for unit in selected:
        for node in _children(unit):
            head = _atom(node, 0)
            if head == "pin":
                pin_items, counted = _symbol_pin_items(
                    node, show_names, show_numbers, name_offset
                )
                items.extend(pin_items)
                if counted:
                    pin_count += 1
            elif head in (
                "rectangle", "polyline", "bezier", "circle", "arc", "text",
                "image", "bitmap",
            ):
                _symbol_graphic_items(node, items, warnings)

    # Visible properties (Reference, Value and any other shown field)
    for prop in _children(symbol_node, "property"):
        name = _atom(prop, 1) or ""
        value = (_atom(prop, 2) or "").replace("\n", " ")
        at = _child(prop, "at")
        if at is None or not value.strip() or _node_hidden(prop):
            continue
        style = _text_style(_child(prop, "effects"))
        if style.hidden:
            continue
        colour = SYMBOL_PROPERTY if name in ("Reference", "Value") else SYMBOL_FIELD
        items.append(
            TextItem(
                _float(at, 1),
                -_float(at, 2),
                value,
                style.size,
                colour,
                style.h_align,
                style.v_align,
                _float(at, 3, 0.0),
                style.bold,
            )
        )

    scene = _make_scene(items, SYMBOL_BG, "This symbol has no drawable graphics.")
    return scene, props, pin_count


# Footprint parsing. KiCad footprint coordinates already use Y down.
def _layer_colour(layer: str | None) -> str:
    layer = layer or "F.SilkS"
    if layer in _FOOTPRINT_LAYER_COLOURS:
        return _FOOTPRINT_LAYER_COLOURS[layer]
    if layer.endswith(".Cu"):
        return "#1D4ED8" if layer.startswith("B.") else "#B91C1C"
    return _FOOTPRINT_DEFAULT_LAYER_COLOUR


def _footprint_filled(node: object) -> bool:
    fill = _child(node, "fill")
    if fill is None:
        return False
    if len(fill) >= 2 and isinstance(fill[1], str):
        return fill[1].lower() in ("yes", "solid", "true")
    kind = _child(fill, "type")
    if kind is not None:
        return (_atom(kind, 1, "none") or "none").lower() in ("solid", "yes")
    return False


def _pad_colours(layers: list[str]) -> tuple[str, str]:
    if "F.Cu" in layers or "*.Cu" in layers:
        return _PAD_STYLES["F.Cu"]
    if "B.Cu" in layers:
        return _PAD_STYLES["B.Cu"]
    for layer in ("F.Mask", "B.Mask", "F.Paste", "B.Paste"):
        if layer in layers:
            return _PAD_STYLES[layer]
    if layers:
        return _layer_colour(layers[0]), FOOTPRINT_BG
    return _PAD_STYLES["F.Cu"]


def _pad_drill_items(
    node: list, x: float, y: float, angle: float, hole_colour: str
) -> list[SceneItem]:
    drill = _child(node, "drill")
    if drill is None:
        return []
    ox = oy = 0.0
    is_oval = False
    numbers: list[float] = []
    for item in drill[1:]:
        if isinstance(item, str):
            if item.lower() == "oval":
                is_oval = True
            else:
                try:
                    numbers.append(float(item))
                except ValueError:
                    pass
        elif _is_node(item, "offset"):
            ox = _float(item, 1, 0.0)
            oy = _float(item, 2, 0.0)
    if not numbers:
        return []
    if is_oval and len(numbers) >= 2:
        dw, dh = abs(numbers[0]), abs(numbers[1])
        if dw <= 0 or dh <= 0:
            return []
        if abs(dw - dh) < 1e-6:
            return [CircleItem(x + ox, y + oy, dw / 2.0, 0.06, hole_colour, FOOTPRINT_BG)]
        pts = _oval_points(x + ox, y + oy, dw, dh, angle)
        return [PolyItem(pts, True, 0.06, hole_colour, FOOTPRINT_BG)]
    diameter = abs(numbers[0])
    if diameter <= 0:
        return []
    return [CircleItem(x + ox, y + oy, diameter / 2.0, 0.06, hole_colour, FOOTPRINT_BG)]


def _parse_pad(
    node: list, warnings: list[str]
) -> tuple[list[SceneItem], list[SceneItem], bool]:
    if len(node) < 4:
        return [], [], False
    pad_type = (_atom(node, 2, "smd") or "smd").lower()
    shape = (_atom(node, 3, "rect") or "rect").lower()
    at = _child(node, "at")
    size = _child(node, "size")
    layers_node = _child(node, "layers")
    if at is None or size is None:
        return [], [], True
    x, y = _float(at, 1), _float(at, 2)
    angle = _float(at, 3, 0.0)
    w = _float(size, 1, 0.0)
    h = _float(size, 2, w)
    layers = (
        [str(value) for value in layers_node[1:] if isinstance(value, str)]
        if layers_node is not None
        else []
    )
    hole_colour = _HOLE_NPTH if pad_type == "np_thru_hole" else _HOLE_PLATED
    drill_items = _pad_drill_items(node, x, y, angle, hole_colour)

    if pad_type == "np_thru_hole":
        return [], drill_items, True
    if w <= 0 or h <= 0:
        return [], drill_items, True
    outline, fill = _pad_colours(layers)
    pad_items: list[SceneItem] = []
    if shape == "circle":
        pad_items.append(CircleItem(x, y, w / 2.0, 0.05, outline, fill))
    elif shape == "oval":
        pad_items.append(PolyItem(_oval_points(x, y, w, h, angle), True, 0.05, outline, fill))
    elif shape == "roundrect":
        ratio_node = _child(node, "roundrect_rratio")
        ratio = _float(ratio_node, 1, 0.25) if ratio_node is not None else 0.25
        radius = max(0.0, min(0.5, ratio)) * min(w, h)
        pts = _roundrect_points(x, y, w, h, radius, angle)
        pad_items.append(PolyItem(pts, True, 0.05, outline, fill))
    elif shape == "trapezoid":
        pad_items.append(PolyItem(_rect_points(x, y, w, h, angle), True, 0.05, outline, fill))
    elif shape == "custom":
        _warn(warnings, "A custom-shaped pad is shown as a rectangle.")
        pad_items.append(PolyItem(_rect_points(x, y, w, h, angle), True, 0.05, outline, fill))
    elif shape == "rect":
        pad_items.append(PolyItem(_rect_points(x, y, w, h, angle), True, 0.05, outline, fill))
    else:
        _warn(warnings, f"Pad shape '{shape}' is shown as a rectangle.")
        pad_items.append(PolyItem(_rect_points(x, y, w, h, angle), True, 0.05, outline, fill))
    return pad_items, drill_items, True


def _fp_text_item(node: list, warnings: list[str]) -> TextItem | None:
    kind = (_atom(node, 1, "") or "").lower()
    if kind not in ("reference", "value"):
        return None  # user/fabrication placeholders (for example %R) are left out
    raw_text = _atom(node, 2, "") or ""
    at = _child(node, "at")
    layer_node = _child(node, "layer")
    if at is None or not raw_text.strip() or _node_hidden(node):
        return None
    style = _text_style(_child(node, "effects"), default_size=1.0)
    if style.hidden:
        return None
    layer = _atom(layer_node, 1, "F.SilkS") if layer_node is not None else "F.SilkS"
    return TextItem(
        _float(at, 1),
        _float(at, 2),
        raw_text.replace("\n", " "),
        style.size,
        _layer_colour(layer),
        style.h_align,
        style.v_align,
        _float(at, 3, 0.0),
        style.bold,
    )


def _footprint_graphic_item(
    node: list, warnings: list[str], graphics: list[SceneItem], texts: list[SceneItem]
) -> None:
    head = _atom(node, 0)
    layer_node = _child(node, "layer")
    layer = _atom(layer_node, 1, "F.SilkS") if layer_node is not None else "F.SilkS"
    colour = _layer_colour(layer)
    width = _shape_width(node, 0.15)
    if head == "fp_line":
        start = _child(node, "start")
        end = _child(node, "end")
        if start is None or end is None:
            return
        graphics.append(
            LineItem(
                _float(start, 1), _float(start, 2),
                _float(end, 1), _float(end, 2),
                width, colour,
            )
        )
    elif head == "fp_rect":
        start = _child(node, "start")
        end = _child(node, "end")
        if start is None or end is None:
            return
        x1, y1 = _float(start, 1), _float(start, 2)
        x2, y2 = _float(end, 1), _float(end, 2)
        hw, hh = abs(x2 - x1) / 2.0, abs(y2 - y1) / 2.0
        fill = colour if _footprint_filled(node) else None
        graphics.append(
            PolyItem(
                _rect_points((x1 + x2) / 2.0, (y1 + y2) / 2.0, hw * 2.0, hh * 2.0),
                True, width, colour, fill,
            )
        )
    elif head == "fp_circle":
        center = _child(node, "center")
        end = _child(node, "end")
        if center is None or end is None:
            return
        cx, cy = _float(center, 1), _float(center, 2)
        r = math.hypot(_float(end, 1) - cx, _float(end, 2) - cy)
        if r > 0:
            graphics.append(CircleItem(cx, cy, r, width, colour, None))
    elif head == "fp_arc":
        start = _child(node, "start")
        end = _child(node, "end")
        if start is None or end is None:
            return
        sx, sy = _float(start, 1), _float(start, 2)
        ex, ey = _float(end, 1), _float(end, 2)
        mid = _child(node, "mid")
        if mid is not None:
            points = _arc_points_3p(
                (sx, sy), (_float(mid, 1), _float(mid, 2)), (ex, ey)
            )
        else:
            angle_node = _child(node, "angle")
            if angle_node is None:
                return
            points = _legacy_arc_points((sx, sy), (ex, ey), _float(angle_node, 1, 0.0))
        if len(points) >= 2:
            graphics.append(PolyItem(tuple(points), False, width, colour, None))
    elif head == "fp_poly":
        xy_nodes = _children(_child(node, "pts"), "xy")
        points = tuple((_float(xy, 1), _float(xy, 2)) for xy in xy_nodes)
        if len(points) >= 2:
            fill = colour if (_footprint_filled(node) and len(points) >= 3) else None
            graphics.append(PolyItem(points, fill is not None, width, colour, fill))
    elif head == "fp_text":
        item = _fp_text_item(node, warnings)
        if item is not None:
            texts.append(item)
    elif head in (
        "fp_text_box", "gr_text", "gr_line", "gr_rect", "gr_circle", "gr_arc",
        "gr_poly", "gr_curve", "gr_text_box", "dimension", "zone", "filled_polygon",
    ):
        _warn(warnings, f"Footprint item '{head}' is not shown in the preview.")


def parse_footprint_scene(
    footprint_node: list, warnings: list[str]
) -> tuple[Scene, str, str, int, bool]:
    pad_items: list[SceneItem] = []
    drill_items: list[SceneItem] = []
    graphics: list[SceneItem] = []
    texts: list[SceneItem] = []
    pad_count = 0

    descr = _child(footprint_node, "descr")
    description = (_atom(descr, 1) or "") if descr is not None else ""
    for node in footprint_node[1:]:
        if not isinstance(node, list) or not node:
            continue
        head = _atom(node, 0)
        if head == "pad":
            pads, drills, counted = _parse_pad(node, warnings)
            pad_items.extend(pads)
            drill_items.extend(drills)
            if counted:
                pad_count += 1
        elif head in ("fp_line", "fp_rect", "fp_circle", "fp_arc", "fp_poly", "fp_text"):
            _footprint_graphic_item(node, warnings, graphics, texts)
        elif head in (
            "fp_text_box", "gr_text", "gr_line", "gr_rect", "gr_circle", "gr_arc",
            "gr_poly", "gr_curve", "gr_text_box", "dimension", "zone", "filled_polygon",
        ):
            _warn(warnings, f"Footprint item '{head}' is not shown in the preview.")

    raw_name = _atom(footprint_node, 1, "") or ""
    name = raw_name.split(":", 1)[1] if ":" in raw_name else raw_name
    items = pad_items + graphics + drill_items + texts
    scene = _make_scene(items, FOOTPRINT_BG, "This footprint has no drawable graphics.")
    has_model = _child(footprint_node, "model") is not None
    return scene, name, description, pad_count, has_model


# High level: files -> PartPreview
def load_preview_files(
    symbol_path: Path | str, footprint_path: Path | str, lcsc_id: str
) -> PartPreview:
    """Parse one ``.kicad_sym`` and one ``.kicad_mod`` file into a preview."""
    try:
        symbol_text = Path(symbol_path).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise PreviewError(f"Could not read the preview symbol file: {exc}") from exc
    try:
        footprint_text = Path(footprint_path).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise PreviewError(f"Could not read the preview footprint file: {exc}") from exc
    try:
        symbol_root = _parse(_tokenize(symbol_text))
        footprint_root = _parse(_tokenize(footprint_text))
    except Exception as exc:
        raise PreviewError(f"Could not parse the preview files: {exc}") from exc
    if not isinstance(symbol_root, list) or not _is_node(symbol_root, "kicad_symbol_lib"):
        raise PreviewError("The preview symbol file is not a KiCad symbol library.")
    if not isinstance(footprint_root, list) or _atom(footprint_root, 0) not in ("module", "footprint"):
        raise PreviewError("The preview footprint file is not a KiCad footprint.")

    warnings: list[str] = []
    symbols = _children(symbol_root, "symbol")
    symbol_node = _choose_symbol(symbols, lcsc_id)
    if symbol_node is None:
        raise PreviewError(f"The preview symbol library does not contain a symbol for {lcsc_id}.")
    symbol_scene, props, pin_count = parse_symbol_scene(symbol_node, warnings)
    symbol_units: list[tuple[str, Scene]] = []
    numbers = _unit_numbers(symbol_node)
    if len(numbers) > 1:
        for number in numbers:
            scene, _, _ = parse_symbol_scene(symbol_node, warnings, number)
            symbol_units.append((_unit_label(number), scene))
        # Count the pins of all units; pins shared by all units only once.
        pin_count = sum(
            1
            for unit in _children(symbol_node, "symbol")
            if (_unit_and_style(unit) or (0, 1))[1] in (0, 1)
            for pin in _children(unit, "pin")
            if _symbol_pin_items(pin, False, False, 0.0)[1]
        )
    footprint_scene, footprint_name, footprint_descr, pad_count, has_model = parse_footprint_scene(
        footprint_root, warnings
    )
    symbol_name = _atom(symbol_node, 1) or ""
    description = (
        props.get("ki_description")
        or props.get("Description")
        or footprint_descr
        or ""
    ).strip()
    return PartPreview(
        lcsc_id=lcsc_id,
        symbol_name=symbol_name,
        footprint_name=footprint_name,
        description=description,
        pin_count=pin_count,
        pad_count=pad_count,
        symbol=symbol_scene,
        footprint=footprint_scene,
        warnings=warnings,
        has_model=has_model,
        symbol_units=symbol_units,
    )


# Fetch into a temporary folder (no library, index, table or settings writes)
def _extract_tool_error(lines: list[str]) -> str:
    candidates = [line.strip() for line in lines if line.strip()]
    for line in reversed(candidates):
        upper = line.upper()
        if "[ERROR]" in upper or "ERROR:" in upper:
            return line[:300]
    for line in reversed(candidates):
        if not line.startswith("-- easyeda2kicad"):
            return line[:300]
    return ""


def _remove_tree(path: Path) -> None:
    for attempt in range(4):
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            return
        except OSError:
            if attempt == 3:
                _log.warning("Could not remove the temporary preview folder: %s", path)
                return
            time.sleep(0.15 * (attempt + 1))


def fetch_part_preview(
    part_id: str,
    *,
    cancel_event: threading.Event | None = None,
    process_callback: Callable[[subprocess.Popen[str] | None], None] | None = None,
) -> PartPreview:
    """Fetch *part_id* into a temporary folder and return its preview.

    The temporary folder is always removed before returning. Raises
    :class:`PreviewError` with a user-readable message on failure.
    """
    lcsc_id = str(part_id or "").strip().upper()
    if not _LCSC_ID_RE.fullmatch(lcsc_id):
        raise PreviewError(f"Invalid LCSC ID: {part_id}")
    try:
        temp_dir = Path(tempfile.mkdtemp(prefix="lcsc-preview-"))
    except OSError as exc:
        raise PreviewError(f"Could not create a temporary folder for the preview: {exc}") from exc

    output_lines: list[str] = []
    process: subprocess.Popen[str] | None = None
    try:
        cmd = [
            sys.executable, "-u", "-m", "easyeda2kicad",
            "--symbol", "--footprint", "--lcsc_id", lcsc_id,
            "--output", str(temp_dir / "easyeda"),
        ]
        env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
        try:
            process = subprocess.Popen(
                cmd,
                cwd=str(temp_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            )
        except OSError as exc:
            raise PreviewError(f"easyeda2kicad could not be started: {exc}") from exc
        if process_callback is not None:
            process_callback(process)
        assert process.stdout is not None
        for line in process.stdout:
            output_lines.append(line.rstrip("\r\n"))
            if cancel_event is not None and cancel_event.is_set() and process.poll() is None:
                try:
                    process.terminate()
                except OSError:
                    pass
        try:
            returncode = process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            returncode = process.wait()
        if process_callback is not None:
            process_callback(None)
            process = None
        if cancel_event is not None and cancel_event.is_set():
            raise PreviewError("Preview cancelled.")
        if returncode != 0 and not any(temp_dir.rglob("*.kicad_sym")):
            detail = _extract_tool_error(output_lines)
            raise PreviewError(
                detail or f"easyeda2kicad could not fetch {lcsc_id} (exit code {returncode})."
            )
        symbol_files = sorted(temp_dir.rglob("*.kicad_sym"))
        footprint_files = sorted(temp_dir.rglob("*.kicad_mod"))
        if not symbol_files or not footprint_files:
            detail = _extract_tool_error(output_lines)
            if detail:
                raise PreviewError(detail)
            missing = "symbol and footprint" if not symbol_files and not footprint_files else (
                "symbol" if not symbol_files else "footprint"
            )
            raise PreviewError(f"easyeda2kicad did not return a {missing} for {lcsc_id}.")
        preview = load_preview_files(symbol_files[0], footprint_files[0], lcsc_id)
        _log.debug(
            "Preview fetched for %s: %s / %s", lcsc_id, preview.symbol_name, preview.footprint_name
        )
        return preview
    finally:
        if process is not None:
            try:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
            except OSError:
                pass
            try:
                if process.stdout is not None:
                    process.stdout.close()
            except Exception:
                pass
            if process_callback is not None:
                try:
                    process_callback(None)
                except Exception:
                    pass
        _remove_tree(temp_dir)
