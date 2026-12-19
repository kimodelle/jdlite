#!/usr/bin/env python3
"""Run the JDLite copy installed next to this file."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from jdlite.config import PYQT6_MISSING_HINT, is_pyqt6_import_error  # noqa: E402


def _run() -> int:
    try:
        from jdlite.app import main
    except ImportError as exc:
        if is_pyqt6_import_error(exc):
            print(PYQT6_MISSING_HINT, file=sys.stderr)
            return 1
        raise
    return main()


if __name__ == "__main__":
    raise SystemExit(_run())
