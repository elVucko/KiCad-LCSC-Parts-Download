from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from . import LIBRARY_BASENAME
from .library_manager import _fp_path, read_state, save_state
from .supplier_parts import _properties, _symbols


def fetch_reference(pid: str, cancelled=lambda: False) -> tuple[str, str]:
    with tempfile.TemporaryDirectory(prefix="lcsc-reference-") as temp:
        folder = Path(temp)
        cmd = [sys.executable, "-u", "-m", "easyeda2kicad", "--full", "--lcsc_id", pid,
               "--output", str(folder / LIBRARY_BASENAME)]
        proc = subprocess.Popen(cmd, cwd=folder, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
        deadline = time.monotonic() + 120
        try:
            while True:
                try:
                    output, _ = proc.communicate(timeout=0.5)
                    break
                except subprocess.TimeoutExpired:
                    if cancelled() or time.monotonic() >= deadline:
                        raise ValueError("Cancelled or timed out")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
        sym = folder / f"{LIBRARY_BASENAME}.kicad_sym"
        if not sym.is_file():
            message = next((line.strip() for line in output.decode("utf-8", "replace").splitlines()
                            if "[ERROR]" in line), "")
            raise ValueError(message or f"LCSC conversion failed (exit {proc.returncode})")
        text = sym.read_text(encoding="utf-8")
        candidates = list(_symbols(text))
        if len(candidates) != 1:
            raise ValueError("Could not identify the reference symbol")
        start, end, node = candidates[0]
        fp = _fp_path(folder, _properties(node))
        if not fp or not fp.is_file():
            raise ValueError("Reference footprint unavailable")
        return text[start:end], fp.read_text(encoding="utf-8")


def update_references(folder, rows, cancelled, progress):
    state = read_state(folder)
    baseline = state.setdefault("baseline", {})
    errors = []
    with ThreadPoolExecutor(max_workers=3) as pool:
        tasks = {pool.submit(fetch_reference, row["id"], cancelled): row for row in rows}
        for future in as_completed(tasks):
            if cancelled():
                for task in tasks:
                    task.cancel()
                break
            row = tasks[future]
            try:
                symbol, footprint = future.result()
                baseline[row["name"]] = {"source": "lcsc", "symbol_text": symbol,
                                         "footprint_text": footprint}
                save_state(folder, state)
            except (OSError, ValueError, IndexError) as exc:
                errors.append(f'{row["id"]}: {exc}')
            progress(row["id"])
    return errors
