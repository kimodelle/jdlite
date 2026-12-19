import sys

from .config import PYQT6_MISSING_HINT, is_pyqt6_import_error


def _run() -> int:
    try:
        from .app import main
    except ImportError as exc:
        if is_pyqt6_import_error(exc):
            print(PYQT6_MISSING_HINT, file=sys.stderr)
            return 1
        raise
    return main()


if __name__ == "__main__":
    sys.exit(_run())
