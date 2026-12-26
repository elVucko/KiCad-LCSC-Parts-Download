from __future__ import annotations

import json
import os
import re
import time
import zipfile
from pathlib import Path

from . import LIBRARY_BASENAME
from .supplier_parts import _properties, _symbols


_STATE = "lcsc_manager.json"
_MODELS = re.compile(r'\(\s*model\s+"([^"]+)"')


def read_state(folder: Path) -> dict:
    path = folder / _STATE
    if not path.exists():
        return {"baseline": {}, "prices": {}}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("baseline", {}), dict) or not isinstance(data.get("prices", {}), dict):
        raise ValueError("Invalid Library Manager record.")
    return data


def save_state(folder: Path, data: dict) -> None:
    path = folder / _STATE
    temp = path.with_suffix(".json.tmp")
    temp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(temp, path)


def _fp_path(folder: Path, props: dict) -> Path | None:
    nick, _, name = props.get("footprint", "").partition(":")
    if nick != LIBRARY_BASENAME or not name or "/" in name or "\\" in name or name in (".", ".."):
        return None
    return folder / f"{LIBRARY_BASENAME}.pretty" / (name + ".kicad_mod")


def _pid(props: dict) -> str:
    for key in ("lcsc part", "lcsc", "lcsc part number", "value"):
        value = str(props.get(key, "")).strip().upper()
        if re.fullmatch(r"C\d{1,10}", value):
            return value
    return ""


def scan_library(folder: Path) -> list[dict]:
    path = folder / f"{LIBRARY_BASENAME}.kicad_sym"
    if not path.is_file():
        return []
    text = path.read_text(encoding="utf-8")
    state = read_state(folder)
    rows = []
    for _, _, node in _symbols(text):
        if len(node) < 2 or not isinstance(node[1], str):
            continue
        props = _properties(node)
        pid = _pid(props)
        if not pid:
            continue
        name = node[1]
        fp = _fp_path(folder, props)
        fp_text = fp.read_text(encoding="utf-8") if fp and fp.is_file() else ""
        models = []
        if fp_text:
            models = _MODELS.findall(fp_text)
        fp_ref = props.get("footprint", "").strip()
        if not fp_ref:
            fp_link, model_link = "No link", "—"
        elif ":" not in fp_ref:
            fp_link, model_link = "Invalid link", "Unknown"
        elif fp is None:
            fp_link = "Invalid link" if fp_ref.partition(":")[0] == LIBRARY_BASENAME else "External link"
            model_link = "Unknown"
        elif not fp_text:
            fp_link, model_link = "File missing", "Unknown"
        else:
            fp_link, model_link = "Linked", "Linked" if models else "No link"
        rows.append({"name": name, "id": pid, "properties": props, "footprint": fp,
                     "quantity": max(1, min(1000000, int(state.get("quantities", {}).get(name, 1)))),
                     "models": models, "footprint_link": fp_link, "model_link": model_link,
                     "prices": state.get("prices", {}).get(pid, {}),
                     "numbers": state.get("numbers", {}).get(pid, {}), "price_errors": state.get("price_errors", {}).get(pid, {}),
                     "price_checks": state.get("price_checks", {}).get(pid, {})})
    return rows


def record_downloads(folder: Path, ids: list[str]) -> None:
    if not ids:
        return
    _record_baselines(folder, {r["name"] for r in scan_library(folder) if r["id"] in set(ids)}, "download")


def record_current(folder: Path, names: set[str]) -> None:
    _record_baselines(folder, names, "manual")


def _record_baselines(folder: Path, names: set[str], source: str) -> None:
    if not names:
        return
    state = read_state(folder)
    baseline = state.setdefault("baseline", {})
    sym_text = (folder / f"{LIBRARY_BASENAME}.kicad_sym").read_text(encoding="utf-8")
    blocks = {n[1]: sym_text[a:b] for a, b, n in _symbols(sym_text) if len(n) > 1}
    for row in scan_library(folder):
        if row["name"] in names:
            block = blocks.get(row["name"], "")
            fp = row["footprint"]
            baseline[row["name"]] = {
                "source": source,
                "symbol_text": block,
                "footprint_text": fp.read_text(encoding="utf-8") if fp and fp.is_file() else "",
            }
    save_state(folder, state)


def comparison(folder: Path, name: str, kind: str) -> str:
    import difflib
    baseline = read_state(folder).get("baseline", {}).get(name, {})
    old = baseline.get(kind + "_text")
    if not old:
        return "No original snapshot is available for this item."
    text = (folder / f"{LIBRARY_BASENAME}.kicad_sym").read_text(encoding="utf-8")
    match = next(((a, b, n) for a, b, n in _symbols(text) if n[1] == name), None)
    if not match:
        return "Symbol no longer exists."
    a, b, node = match
    if kind == "symbol":
        current = text[a:b]
    else:
        fp = _fp_path(folder, _properties(node))
        current = fp.read_text(encoding="utf-8") if fp and fp.is_file() else ""
    return "".join(difflib.unified_diff(old.splitlines(keepends=True), current.splitlines(keepends=True),
                                        fromfile="Downloaded", tofile="Current")) or "No changes."


def delete_symbols(folder: Path, names: set[str], remove_footprints: bool, project: Path | None) -> Path:
    folder = folder.resolve()
    sym = folder / f"{LIBRARY_BASENAME}.kicad_sym"
    text = sym.read_text(encoding="utf-8")
    blocks = list(_symbols(text))
    selected = [(a, b, n) for a, b, n in blocks if len(n) > 1 and n[1] in names]
    if len(selected) != len(names) or not selected:
        raise ValueError("The library changed. Refresh and select the symbols again.")
    remaining = [n for _, _, n in blocks if n[1] not in names]
    for node in remaining:
        for item in node:
            if isinstance(item, list) and len(item) > 1 and item[0] == "extends" and item[1] in names:
                raise ValueError("A remaining symbol extends a selected symbol. Remove the dependent symbol first.")
    used_fp = {_fp_path(folder, _properties(n)) for n in remaining}
    fps = set()
    if remove_footprints:
        fps = {_fp_path(folder, _properties(n)) for _, _, n in selected} - used_fp - {None}
        fps = {p for p in fps if p.is_file()}
    state_path = folder / _STATE
    index_path = folder / "lcsc_index.json"
    state = read_state(folder)
    index = json.loads(index_path.read_text(encoding="utf-8")) if index_path.is_file() else None
    if index is not None and not isinstance(index, dict):
        raise ValueError("Invalid LCSC index. No files were changed.")
    backup_dir = folder / ".lcsc-manager-backups"
    backup_dir.mkdir(exist_ok=True)
    import uuid
    backup = backup_dir / (time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8] + ".zip")
    files = [sym, *sorted(fps), *[p for p in (state_path, index_path) if p.is_file()]]
    with zipfile.ZipFile(backup, "x", zipfile.ZIP_DEFLATED) as archive:
        for p in files:
            archive.write(p, p.relative_to(folder).as_posix())
    for a, b, _ in reversed(selected):
        text = text[:a] + text[b:]
    for name in names:
        state.get("baseline", {}).pop(name, None)
        state.get("quantities", {}).pop(name, None)
    remaining_ids = {_pid(_properties(n)) for n in remaining}
    selected_ids = {_pid(_properties(n)) for _, _, n in selected} - remaining_ids
    for pid in selected_ids:
        state.get("prices", {}).pop(pid, None)
    try:
        tmp = sym.with_suffix(".kicad_sym.tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, sym)
        if index is not None:
            for pid in selected_ids:
                index.pop(pid, None)
            tmp_index = index_path.with_suffix(".json.tmp")
            tmp_index.write_text(json.dumps(index, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            os.replace(tmp_index, index_path)
        save_state(folder, state)
        for p in fps:
            p.unlink()
    except OSError:
        with zipfile.ZipFile(backup) as archive:
            for member in archive.namelist():
                (folder / member).write_bytes(archive.read(member))
        raise
    return backup


def project_references(project: Path | None, names: set[str]) -> list[str]:
    if not project or not project.is_dir():
        return []
    needles = [f'{LIBRARY_BASENAME}:{name}' for name in names]
    found = []
    for pattern in ("*.kicad_sch", "*.kicad_pcb"):
        for path in project.rglob(pattern):
            try:
                text = path.read_text(encoding="utf-8")
                if any(s in text for s in needles):
                    found.append(str(path))
            except (OSError, UnicodeError):
                continue
    return found
