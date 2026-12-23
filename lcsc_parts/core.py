"""UI-independent logic for LCSC.

Everything in this module can be imported and tested without wxPython or a
running KiCad (a minimal fake ``kicad`` object is enough for most functions).
"""
from __future__ import annotations

import sys
import time
import json
import logging
import os
import re
import subprocess
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable

from . import LIBRARY_BASENAME, PLUGIN_IDENTIFIER

_log = logging.getLogger("lcsc_parts")

#: LCSC codes look like "C2040" or "C25804": the letter C followed by digits.
_LCSC_TOKEN_RE = re.compile(r"^[Cc]\d{1,10}$")
_TOKEN_SPLIT_RE = re.compile(r"[\s,;]+")


# Download output and part index
# easyeda2kicad prints lines like:
#   "Created Kicad symbol for ID : C2040"
#   "Symbol name : RP2040"
_SYMBOL_NAME_RE = re.compile(r"Symbol\s+name\s*:\s*(.+)", re.IGNORECASE)
_CREATED_SYMBOL_RE = re.compile(r"Created\s+Kicad\s+symbol\s+for\s+ID\s*:\s*(C\d+)", re.IGNORECASE)
_CREATED_FOOTPRINT_RE = re.compile(r"Created\s+Kicad\s+footprint\s+for\s+ID\s*:\s*(C\d+)", re.IGNORECASE)

#: Side-car index of downloaded parts, stored inside the library folder.
INDEX_FILE_NAME = "lcsc_index.json"


_FOOTPRINT_EXISTS_RE = re.compile(r"Footprint\s+for\s+(C\d+)\s+already\s+exists", re.IGNORECASE)


def extract_created_parts(output_lines: list[str]) -> dict[str, str]:
    """Return parts for which both symbol and footprint creation were reported."""
    symbol_names: dict[str, str] = {}
    symbol_ids: set[str] = set()
    footprint_ids: set[str] = set()
    current: str | None = None
    for line in output_lines:
        m = _CREATED_SYMBOL_RE.search(line)
        if m:
            current = m.group(1).upper()
            symbol_ids.add(current)
            symbol_names.setdefault(current, "")
            continue
        m = _CREATED_FOOTPRINT_RE.search(line)
        if m:
            footprint_ids.add(m.group(1).upper())
            current = None
            continue
        m = _FOOTPRINT_EXISTS_RE.search(line)
        if m:
            # Another part with the same package: the existing footprint is reused.
            footprint_ids.add(m.group(1).upper())
            current = None
            continue
        m = _SYMBOL_NAME_RE.search(line)
        if m and current:
            symbol_names[current] = m.group(1).strip()
    return {
        pid: symbol_names[pid]
        for pid in symbol_ids & footprint_ids
    }


def _index_path(library_dir: Path) -> Path:
    return library_dir / INDEX_FILE_NAME


def load_index(library_dir: Path) -> dict[str, dict]:
    """Return ``{lcsc_id: {"symbol": name, "updated": ...}}`` for known parts."""
    try:
        data = json.loads(_index_path(library_dir).read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): v for k, v in data.items() if isinstance(v, dict)}


def save_index(library_dir: Path, index: dict[str, dict]) -> None:
    path = _index_path(library_dir)
    try:
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(index, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        _log.warning("Could not write part index (%s): %s", path, exc)
        
        
def _complete_lcsc_ids(text: str, library_dir: Path) -> set[str]:
    """LCSC IDs of symbols whose footprint is not missing from our library."""
    from .project_libs import _parse, _tokenize

    found: set[str] = set()
    tokens = _tokenize(text)
    if not tokens:
        return found
    root = _parse(tokens)
    for node in root:
        if not (isinstance(node, list) and node and node[0] == "symbol"):
            continue
        props = {
            item[1].lower(): item[2]
            for item in node
            if isinstance(item, list) and len(item) >= 3 and item[0] == "property"
        }
        nick, _, footprint = props.get("footprint", "").partition(":")
        if nick == LIBRARY_BASENAME and footprint:
            mod = library_dir / f"{LIBRARY_BASENAME}.pretty" / f"{footprint}.kicad_mod"
            if not mod.is_file():
                continue
        for name, value in props.items():
            if name != "reference" and re.fullmatch(r"[Cc]\d{1,10}", value):
                found.add(value.upper())
    return found


def _adopt_existing_parts(library_dir: Path) -> dict[str, dict]:
    """Synchronise the index with the symbol library.

    Parts added manually are adopted; deleted or incomplete parts are removed.
    """
    index = load_index(library_dir)
    sym_lib = library_dir / f"{LIBRARY_BASENAME}.kicad_sym"
    try:
        text = sym_lib.read_text(encoding="utf-8") if sym_lib.is_file() else ""
        found = _complete_lcsc_ids(text, library_dir)
    except (OSError, ValueError, IndexError):
        # Unreadable or damaged library: keep the index as it is.
        return index

    removed_count = sum(1 for pid in index if pid not in found)
    if removed_count:
        index = {pid: entry for pid, entry in index.items() if pid in found}

    added_count = 0
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    for pid in found:
        if pid not in index:
            index[pid] = {"symbol": "", "updated": stamp, "adopted": True}
            added_count += 1
    if added_count > 0 or removed_count > 0:
        save_index(library_dir, index)
        if added_count:
            _log.info("Adopted %d existing part(s) from the symbol library into the index.", added_count)
        if removed_count:
            _log.info("Removed %d stale part(s) from the index.", removed_count)
    return index


# KiCad board and project context
@dataclass
class BoardContext:
    """What we know about the PCB currently open in KiCad."""

    board_path: Path | None = None
    project_dir: Path | None = None
    error: str | None = None
    from_schematic: bool = False

    @property
    def board_dir(self) -> Path | None:
        """The folder that should own ``libs/easyeda`` for this board."""
        if self.board_path is not None and self.board_path.is_file():
            return self.board_path.parent
        if self.project_dir is not None and self.project_dir.is_dir():
            return self.project_dir
        return None

    @property
    def board_name(self) -> str | None:
        if self.board_path is not None:
            return self.board_path.name
        return None


def query_board_context(kicad: Any) -> BoardContext:
    """Ask KiCad (through kipy) for the open board and its project folder.

    In KiCad 11 ``Board.name`` only holds the board file name (for example
    ``pic_programmer.kicad_pcb``); the directory comes from the document's
    project specifier (``board.get_project().path``).  Absolute board file
    names are accepted as well, just in case a future version returns one.
    """
    if kicad is None:
        return BoardContext(error="Not connected to KiCad")

    try:
        board = kicad.get_board()
    except Exception as exc:  # ApiError, ConnectionError, ...
        # No PCB is open: the action may come from the Schematic Editor.
        context = _query_schematic_context(kicad)
        if context is None or context.project_dir is None:
            # KiCad 10 cannot report the open schematic over the API.
            env_dir = _project_dir_from_environment()
            if env_dir is not None:
                context = BoardContext(project_dir=env_dir, from_schematic=True)
        return context or BoardContext(error=str(exc) or type(exc).__name__)

    project_dir: Path | None = None
    try:
        project_path = str(getattr(board.get_project(), "path", "") or "").strip()
        if project_path:
            project_dir = Path(project_path)
    except Exception as exc:
        _log.debug("Could not query project path: %s", exc)
    if project_dir is None:
        project_dir = _project_dir_from_environment()

    board_name = ""
    try:
        board_name = str(getattr(board, "name", "") or "").strip()
    except Exception as exc:
        _log.debug("Could not query board name: %s", exc)

    board_path: Path | None = None
    if board_name:
        candidate = Path(board_name)
        if candidate.is_absolute():
            board_path = candidate
        elif project_dir is not None:
            board_path = project_dir / candidate
        elif candidate.is_file():
            board_path = candidate.resolve()

    if board_path is not None and not board_path.is_file():
        # The document is open in KiCad but has not been written to disk yet
        # (or the API returned an unusual path) - do not guess a directory.
        board_path = None

    return BoardContext(board_path=board_path, project_dir=project_dir, error=None)


def _project_dir_from_environment() -> Path | None:
    """The project folder from KIPRJMOD, inherited from the KiCad process."""
    value = os.environ.get("KIPRJMOD", "").strip()
    if not value:
        return None
    path = Path(value)
    try:
        return path if path.is_absolute() and any(path.glob("*.kicad_pro")) else None
    except OSError:
        return None


def _query_schematic_context(kicad: Any) -> BoardContext | None:
    """Project folder of the open schematic (KiCad 11), or None if there is none."""
    try:
        from kipy.proto.common.types import DocumentType

        documents = kicad.get_open_documents(DocumentType.DOCTYPE_SCHEMATIC)
        if not documents:
            return None
        path = str(documents[0].project.path or "").strip()
    except Exception as exc:
        _log.debug("Could not query the open schematic: %s", exc)
        return None
    return BoardContext(project_dir=Path(path) if path else None, from_schematic=True)


def default_library_dir(context: BoardContext | None) -> Path | None:
    """The original plugin's destination: ``<board folder>/libs/easyeda``."""
    if context is None:
        return None
    base = context.board_dir
    if base is None:
        return None
    return base / "libs" / "easyeda"


def is_within_project(path: Path | str, project_dir: Path | str | None) -> bool:
    """True if *path* is inside *project_dir* (after resolving both)."""
    if project_dir is None or path is None or str(path) == "":
        return False
    try:
        Path(path).resolve().relative_to(Path(project_dir).resolve())
        return True
    except (ValueError, OSError):
        return False


# LCSC ID parsing and validation
def tokenize_lcsc_ids(text: str) -> list[str]:
    """Split user input on commas, semicolons and whitespace."""
    stripped = (text or "").strip()
    if not stripped:
        return []
    return [token for token in _TOKEN_SPLIT_RE.split(stripped) if token]


def parse_lcsc_ids(text: str) -> tuple[list[str], list[str]]:
    """Return ``(valid_ids, invalid_tokens)``.

    Valid IDs are normalised to upper case (``c2040`` -> ``C2040``) and
    duplicates are removed while preserving order.
    """
    valid: list[str] = []
    invalid: list[str] = []
    for token in tokenize_lcsc_ids(text):
        if _LCSC_TOKEN_RE.fullmatch(token):
            normalised = "C" + token[1:]
            if normalised not in valid:
                valid.append(normalised)
        else:
            invalid.append(token)
    return valid, invalid


# Persistent settings
@dataclass
class AppSettings:
    use_custom_folder: bool = False
    custom_folder: str = ""
    relative_3d: bool = True


class SettingsStore:
    """Tiny JSON settings store in KiCad's plugin settings directory."""

    def __init__(self, directory: Path | str):
        self.directory = Path(directory)
        self.path = self.directory / "settings.json"

    @classmethod
    def for_kicad(cls, kicad: Any) -> "SettingsStore":
        directory: Path | None = None
        if kicad is not None:
            try:
                raw = kicad.get_plugin_settings_path(PLUGIN_IDENTIFIER)
                if raw:
                    directory = Path(raw)
            except Exception as exc:
                _log.debug("Could not query plugin settings path: %s", exc)
        if directory is None:
            base = os.environ.get("APPDATA") or os.environ.get("XDG_CONFIG_HOME")
            if base:
                directory = Path(base) / "kicad" / "lcsc-parts"
            else:
                directory = Path.home() / ".config" / "lcsc-parts"
        return cls(directory)

    def load(self) -> AppSettings:
        try:
            raw = self.path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except FileNotFoundError:
            return AppSettings()
        except Exception as exc:
            _log.warning("Could not read settings (%s): %s", self.path, exc)
            return AppSettings()
        if not isinstance(data, dict):
            return AppSettings()
        custom_folder = data.get("custom_folder", "")
        return AppSettings(
            use_custom_folder=bool(data.get("use_custom_folder", False)),
            custom_folder=custom_folder if isinstance(custom_folder, str) else "",
            relative_3d=bool(data.get("relative_3d", True)),
        )

    def save(self, settings: AppSettings) -> bool:
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            tmp_path = self.path.with_name(self.path.name + ".tmp")
            tmp_path.write_text(
                json.dumps(asdict(settings), indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            os.replace(tmp_path, self.path)
            return True
        except Exception as exc:
            _log.warning("Could not save settings (%s): %s", self.path, exc)
            return False


# Downloading with easyeda2kicad
class DownloadPreflightError(RuntimeError):
    """Raised when a download cannot even be started (bad path, empty input...)."""


@dataclass
class DownloadOutcome:
    ids: list[str]                          # IDs actually sent to easyeda2kicad
    library_dir: Path
    returncode: int
    error: str | None = None
    requested_ids: list[str] | None = None  # everything the user asked for
    skipped_ids: list[str] | None = None    # already in library -> not touched
    created: dict[str, str] | None = None   # ID -> symbol name (verified)

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and self.error is None

    @property
    def symbol_lib(self) -> Path:
        return self.library_dir / f"{LIBRARY_BASENAME}.kicad_sym"

    @property
    def footprint_dir(self) -> Path:
        return self.library_dir / f"{LIBRARY_BASENAME}.pretty"

    @property
    def models_dir(self) -> Path:
        return self.library_dir / f"{LIBRARY_BASENAME}.3dshapes"


def build_easyeda_args(
    ids: list[str],
    lib_base: Path,
    project_relative: bool = False,
    overwrite: bool = False,
) -> list[str]:
    """Build the command-line arguments for easyeda2kicad.

    ``lib_base`` is the output path without an extension. The tool creates
    ``easyeda.kicad_sym``, ``easyeda.pretty/`` and ``easyeda.3dshapes/`` in
    ``lib_base.parent``.
    """
    args = ["--full", "--lcsc_id", *ids, "--output", str(lib_base)]
    if overwrite:
        args.append("--overwrite")
    if project_relative:
        args.append("--project-relative")
    return args


def _restore_symbol_lib(path: Path, backup: bytes | None) -> None:
    """Put the symbol library back to its state before a failed download."""
    try:
        if backup is None:
            path.unlink(missing_ok=True)
        else:
            path.write_bytes(backup)
    except OSError as exc:
        _log.warning("Could not restore the symbol library (%s): %s", path, exc)


def run_download(
    ids: list[str],
    library_dir: Path | str,
    *,
    project_dir: Path | str | None = None,
    project_relative: bool = False,
    overwrite: bool = False,
    cancel_event: threading.Event | None = None,
    process_callback: Callable[[subprocess.Popen[str] | None], None] | None = None,
) -> DownloadOutcome:
    """Download the given LCSC parts into *library_dir* using easyeda2kicad.

    *library_dir* is the folder that will contain ``easyeda.kicad_sym``,
    ``easyeda.pretty/`` and ``easyeda.3dshapes/``.  It is created when missing.

    Parts that are already present in the library index are skipped unless
    *overwrite* is True, so symbols the user edited in KiCad are never
    replaced by accident (they are simply not passed to easyeda2kicad).
    """
    normalised: list[str] = []
    for raw_id in ids:
        value = str(raw_id).strip().upper()
        if value and value not in normalised:
            normalised.append(value)
    if not normalised:
        raise DownloadPreflightError("No LCSC IDs were given.")
    bad = [value for value in normalised if not _LCSC_TOKEN_RE.fullmatch(value)]
    if bad:
        raise DownloadPreflightError(f"Invalid LCSC ID(s): {', '.join(bad)}")

    library_dir = Path(library_dir).expanduser().resolve()
    lib_base = library_dir / LIBRARY_BASENAME

    # easyeda2kicad treats an existing directory passed to --output as "put
    # easyeda2kicad.* inside this folder".  A directory called "easyeda"
    # would silently change the library name, so reject this destination.
    if lib_base.is_dir():
        raise DownloadPreflightError(
            f"A folder named '{LIBRARY_BASENAME}' already exists at {lib_base}. "
            "Choose a different library folder so the library keeps its name."
        )

    try:
        library_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise DownloadPreflightError(f"Cannot create library folder {library_dir}: {exc}") from exc

    project_root: Path | None = None
    if project_relative:
        if project_dir is None or str(project_dir).strip() == "":
            raise DownloadPreflightError("Project-relative 3D paths need an open KiCad project.")
        project_root = Path(project_dir).resolve()
        if not is_within_project(library_dir, project_root):
            raise DownloadPreflightError(
                "Project-relative 3D paths are only available when the library folder "
                "is inside the project folder."
            )

    if project_dir is not None and str(project_dir).strip() and is_within_project(
        library_dir, Path(project_dir).resolve()
    ):
        from .project_libs import validate_project_library_tables

        try:
            validate_project_library_tables(library_dir, Path(project_dir).resolve())
        except ValueError as exc:
            raise DownloadPreflightError(str(exc)) from exc

    # Skip known LCSC IDs unless the user explicitly requests replacements.
    index = _adopt_existing_parts(library_dir)
    skipped: list[str] = []
    to_download: list[str] = []
    for pid in normalised:
        if (not overwrite) and pid in index:
            skipped.append(pid)
        else:
            to_download.append(pid)

    if not to_download:
        _log.info("All requested parts are already in the library - nothing to download.")
        return DownloadOutcome(
            ids=[],
            library_dir=library_dir,
            returncode=0,
            requested_ids=list(normalised),
            skipped_ids=skipped,
            created={},
        )

    def cancelled() -> bool:
        return cancel_event is not None and cancel_event.is_set()

    symbol_lib = library_dir / f"{LIBRARY_BASENAME}.kicad_sym"
    created: dict[str, str] = {}
    returncode = 0
    for pid in to_download:
        if cancelled():
            break
        args = build_easyeda_args(
            [pid], lib_base, project_relative=project_relative, overwrite=overwrite
        )
        process: subprocess.Popen[str] | None = None
        captured: list[str] = []
        backup: bytes | None = None
        started = False
        try:
            backup = symbol_lib.read_bytes() if symbol_lib.is_file() else None
            process = subprocess.Popen(
                [sys.executable, "-u", "-m", "easyeda2kicad", *args],
                cwd=project_root,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            )
            started = True
            if process_callback is not None:
                process_callback(process)

            assert process.stdout is not None
            for line in process.stdout:
                captured.append(line.rstrip("\r\n"))
                sys.stdout.write(line)
            code = process.wait()
        except Exception as exc:
            if process is not None and process.poll() is None:
                try:
                    process.terminate()
                    process.wait(timeout=2)
                except (OSError, subprocess.TimeoutExpired):
                    try:
                        process.kill()
                        process.wait()
                    except OSError:
                        pass
            if started:
                _restore_symbol_lib(symbol_lib, backup)
            return DownloadOutcome(
                ids=to_download,
                library_dir=library_dir,
                returncode=1,
                error=f"easyeda2kicad could not be started or completed: {exc}",
                requested_ids=list(normalised),
                skipped_ids=skipped,
                created=created,
            )
        finally:
            if process is not None and process.stdout is not None:
                process.stdout.close()
            if process_callback is not None:
                process_callback(None)

        part = extract_created_parts(captured)
        if pid in part:
            created[pid] = part[pid]
            if any(_FOOTPRINT_EXISTS_RE.search(line) for line in captured):
                _log.info("%s: the existing footprint with the same name is reused.", pid)
            else:
                returncode = returncode or code
        else:
            # Do not leave a symbol without a footprint behind; a retry must work.
            _restore_symbol_lib(symbol_lib, backup)
            returncode = returncode or code or 1

    # Record the parts that were really created so future runs can skip
    # them (and never overwrite user edits).
    if created:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        for pid, sym in created.items():
            index[pid] = {"symbol": sym, "updated": stamp}
        save_index(library_dir, index)

    error = "Download cancelled." if cancelled() else None
    return DownloadOutcome(
        ids=to_download,
        library_dir=library_dir,
        returncode=returncode,
        error=error,
        requested_ids=list(normalised),
        skipped_ids=skipped,
        created=created,
    )


def collect_output_summary(library_dir: Path | str) -> list[tuple[str, Path, int | None]]:
    """Return ``[(label, path, file_count_or_None), ...]`` for existing outputs."""
    library_dir = Path(library_dir)
    summary: list[tuple[str, Path, int | None]] = []
    symbol_lib = library_dir / f"{LIBRARY_BASENAME}.kicad_sym"
    footprint_dir = library_dir / f"{LIBRARY_BASENAME}.pretty"
    models_dir = library_dir / f"{LIBRARY_BASENAME}.3dshapes"
    if symbol_lib.is_file():
        summary.append(("Symbol library", symbol_lib, None))
    if footprint_dir.is_dir():
        summary.append(("Footprints", footprint_dir, len(list(footprint_dir.glob("*.kicad_mod")))))
    if models_dir.is_dir():
        count = sum(1 for item in models_dir.iterdir() if item.is_file())
        summary.append(("3D models", models_dir, count))
    return summary

def make_project_portable(library_dir, project_dir, project_relative_3d=False):
    """Register project libraries and optionally rewrite their 3D paths.
    Returns (messages, level). Only possible when library is inside project."""
    from .project_libs import register_project_libraries, rewrite_3d_paths_to_project
    if project_dir is None:
        return (["No open project - libraries were saved but NOT registered. "
                 "Use the project default folder to make the project portable."], "warn")
    try:
        msgs = register_project_libraries(Path(library_dir), Path(project_dir))
    except ValueError as exc:
        if "already points to" in str(exc):
            return ([str(exc)], "warn")
        return (["Library folder is outside the project - cannot make it portable. "
                 "Use the project default folder (libs/easyeda)."], "warn")
    if project_relative_3d:
        n = rewrite_3d_paths_to_project(Path(library_dir), Path(project_dir))
        msgs.append(f"3D model paths set to ${{KIPRJMOD}} in {n} footprint(s).")
        msgs.append("Portable: zip the whole project folder and it opens anywhere.")
    else:
        msgs.append("3D model paths were left unchanged and may not work on another computer.")
    return (msgs, "info")
