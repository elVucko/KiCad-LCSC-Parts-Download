#!/usr/bin/env python3
from __future__ import annotations
import sys
from pathlib import Path
PLUGIN_DIR = Path(__file__).resolve().parent
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))
# Must run before wx and kipy are imported.
from lcsc_parts.bootstrap import install_stream_guards, log_crash  # noqa: E402
install_stream_guards()
if __name__ == "__main__":
    try:
        from lcsc_parts.app import main  # noqa: E402
        sys.exit(main(sys.argv[1:]))
    except SystemExit:
        raise
    except BaseException:
        import traceback
        log_crash("Fatal error in plugin entry point:\n" + traceback.format_exc())
        sys.exit(1)