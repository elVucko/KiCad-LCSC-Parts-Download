"""Register downloaded libraries in the PROJECT library tables using
${KIPRJMOD} so the project is portable, and heal stale 3D model paths."""
from __future__ import annotations

import re
import logging
from pathlib import Path, PureWindowsPath

from . import LIBRARY_BASENAME

_log = logging.getLogger("lcsc_parts")

_KEYWORDS = {
    "lib",
    "name",
    "type",
    "uri",
    "options",
    "descr",
    "version",
    "sym_lib_table",
    "fp_lib_table",
}


def _tokenize(text: str):
    toks = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c.isspace():
            i += 1
            continue
        if c == "(":
            toks.append(("open", "(", i))
            i += 1
        elif c == ")":
            toks.append(("close", ")", i))
            i += 1
        elif c == '"':
            j = i + 1
            buf = []
            while j < n:
                ch = text[j]
                if ch == "\\" and j + 1 < n:
                    buf.append(text[j + 1])
                    j += 2
                    continue
                if ch == '"':
                    j += 1
                    break
                buf.append(ch)
                j += 1
            toks.append(("atom", "".join(buf), i))
            i = j
        else:
            j = i
            while j < n and not text[j].isspace() and text[j] not in "()":
                j += 1
            toks.append(("atom", text[i:j], i))
            i = j
    return toks


def _parse(tokens):
    pos = 0
    def rd():
        nonlocal pos
        kind, val, _ = tokens[pos]
        pos += 1
        if kind == "open":
            lst = []
            while tokens[pos][0] != "close":
                lst.append(rd())
            pos += 1
            return lst
        return val
    return rd()


def _q(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _ser(node) -> str:
    if isinstance(node, list):
        return "(" + " ".join(_ser(x) for x in node) + ")"
    s = str(node)
    if s in _KEYWORDS or (s and s.isdigit()):
        return s
    return _q(s)


def _lib_node(nick, uri, descr):
    return ["lib", ["name", nick], ["type", "KiCad"],
            ["uri", uri], ["options", ""], ["descr", descr]]


def _find_lib_blocks(text: str, nick: str):
    spans = []
    depth = 0
    start = None
    for kind, val, pos in _tokenize(text):
        if kind == "open":
            depth += 1
            if depth == 2 and start is None:
                start = pos
        elif kind == "close":
            if depth == 2 and start is not None:
                end = pos + 1
                try:
                    node = _parse(_tokenize(text[start:end]))
                    if (isinstance(node, list) and node and node[0] == "lib"
                            and any(isinstance(x, list) and len(x) >= 2
                                    and x[0] == "name" and x[1] == nick
                                    for x in node[1:])):
                        spans.append((start, end))
                except Exception:
                    pass
                start = None
            depth -= 1
    return spans


def _root_close(text: str):
    depth = 0
    last = None
    for kind, val, pos in _tokenize(text):
        if kind == "open":
            depth += 1
        elif kind == "close":
            depth -= 1
            if depth == 0:
                last = pos
    return last


def _ensure_nickname_available(path: Path, nick: str, uri: str) -> None:
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    for a, b in _find_lib_blocks(text, nick):
        try:
            node = _parse(_tokenize(text[a:b]))
            existing_uri = next(
                item[1]
                for item in node[1:]
                if isinstance(item, list) and len(item) >= 2 and item[0] == "uri"
            )
        except (StopIteration, TypeError, IndexError):
            continue
        if existing_uri != uri:
            raise ValueError(
                f"Project library nickname '{nick}' already points to '{existing_uri}'. "
                f"The LCSC plugin did not replace it with '{uri}'. Rename or remove "
                f"the existing '{nick}' entry in the project library table, then retry."
            )


def _upsert(path: Path, root: str, nick: str, uri: str, descr: str) -> None:
    entry = _ser(_lib_node(nick, uri, descr))
    text = path.read_text(encoding="utf-8") if path.is_file() else f"({root}\n  (version 7)\n)\n"
    _ensure_nickname_available(path, nick, uri)

    # Replace matching entries so duplicate table rows are removed.
    for a, b in reversed(_find_lib_blocks(text, nick)):
        line_start = text.rfind("\n", 0, a) + 1
        if text[line_start:a].strip() == "":
            a = line_start
        nl = text.find("\n", b)
        if nl != -1 and text[b:nl].strip() == "":
            b = nl + 1
        text = text[:a] + text[b:]
    close = _root_close(text)
    if close is None:
        text = f"({root}\n  (version 7)\n  {entry}\n)\n"
    else:
        text = text[:close] + "  " + entry + "\n" + text[close:]
    path.write_text(text, encoding="utf-8")


def register_project_libraries(library_dir: Path, project_dir: Path) -> list[str]:
    library_dir = Path(library_dir).resolve()
    project_dir = Path(project_dir).resolve()
    base = "${KIPRJMOD}/" + library_dir.relative_to(project_dir).as_posix()
    msgs = []
    validate_project_library_tables(library_dir, project_dir)
    _upsert(project_dir / "sym-lib-table", "sym_lib_table", LIBRARY_BASENAME,
            base + f"/{LIBRARY_BASENAME}.kicad_sym", "EasyEDA / LCSC parts (portable)")
    msgs.append("Registered symbol library 'easyeda' in project sym-lib-table.")
    _upsert(project_dir / "fp-lib-table", "fp_lib_table", LIBRARY_BASENAME,
            base + f"/{LIBRARY_BASENAME}.pretty", "EasyEDA / LCSC footprints (portable)")
    msgs.append("Registered footprint library 'easyeda' in project fp-lib-table.")
    return msgs


def validate_project_library_tables(library_dir: Path, project_dir: Path) -> None:
    library_dir = Path(library_dir).resolve()
    project_dir = Path(project_dir).resolve()
    _ensure_nickname_available(
        project_dir / "sym-lib-table",
        LIBRARY_BASENAME,
        "${KIPRJMOD}/" + library_dir.relative_to(project_dir).as_posix()
        + f"/{LIBRARY_BASENAME}.kicad_sym",
    )
    _ensure_nickname_available(
        project_dir / "fp-lib-table",
        LIBRARY_BASENAME,
        "${KIPRJMOD}/" + library_dir.relative_to(project_dir).as_posix()
        + f"/{LIBRARY_BASENAME}.pretty",
    )


_MODEL_RE = re.compile(r'(\(\s*model\s+)"([^"]*)"')


def rewrite_3d_paths_to_project(library_dir: Path, project_dir: Path) -> int:
    library_dir = Path(library_dir).resolve()
    project_dir = Path(project_dir).resolve()
    fp_dir = library_dir / f"{LIBRARY_BASENAME}.pretty"
    models_dir = library_dir / f"{LIBRARY_BASENAME}.3dshapes"
    if not fp_dir.is_dir():
        return 0
    changed = 0
    for mod in fp_dir.glob("*.kicad_mod"):
        text = mod.read_text(encoding="utf-8")

        def repl(m: re.Match) -> str:
            raw = m.group(2)
            if "${" in raw:
                return m.group(0)
            normalized_raw = raw.replace("\\\\", "\\")
            p = Path(normalized_raw)
            cand = p if p.is_absolute() else (mod.parent / p)
            # 1) inside the project -> relativize directly
            try:
                rel = cand.resolve().relative_to(project_dir)
                return m.group(1) + '"${KIPRJMOD}/' + rel.as_posix() + '"'
            except (ValueError, OSError):
                pass
            # 2) stale/external path -> heal by filename if model exists in project
            model_name = PureWindowsPath(normalized_raw).name
            target = models_dir / model_name
            if not target.is_file():
                hits = [candidate for candidate in library_dir.rglob(model_name) if candidate.is_file()]
                if len(hits) == 1:
                    target = hits[0]
                else:
                    target = None
                    if len(hits) > 1:
                        _log.warning(
                            "Could not rewrite 3D model path in %s: multiple files named %s exist.",
                            mod,
                            model_name,
                        )
            if target is not None and target.is_file():
                try:
                    rel = target.resolve().relative_to(project_dir)
                    return m.group(1) + '"${KIPRJMOD}/' + rel.as_posix() + '"'
                except (ValueError, OSError):
                    pass
            return m.group(0)

        new = _MODEL_RE.sub(repl, text)
        if new != text:
            mod.write_text(new, encoding="utf-8")
            changed += 1
    return changed
