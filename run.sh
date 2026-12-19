#!/usr/bin/env bash
# Run JDLite straight from this checkout.
set -euo pipefail

HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

find_python() {
    local candidate fallback=""
    for candidate in /usr/bin/python3 "$(command -v python3 2>/dev/null || true)"; do
        [ -n "$candidate" ] || continue
        [ -x "$candidate" ] || continue
        if "$candidate" -E -c 'import PyQt6.QtWidgets' >/dev/null 2>&1; then
            if "$candidate" -E -c 'import PyQt6.QtWebEngineWidgets' >/dev/null 2>&1; then
                printf '%s\n' "$candidate"
                return 0
            fi
            [ -n "$fallback" ] || fallback="$candidate"
        fi
    done
    if [ -n "$fallback" ]; then
        printf '%s\n' "$fallback"
        return 0
    fi
    return 1
}

PYTHON_BIN="$(find_python || true)"
if [ -z "$PYTHON_BIN" ]; then
    echo "error: JDLite needs PyQt6, but no Python 3 interpreter with PyQt6 was found." >&2
    echo "  Debian/Ubuntu/Linux Mint: sudo apt install python3-pyqt6" >&2
    echo "  Artix/Arch: sudo pacman -S python-pyqt6" >&2
    echo "  Virtual environment: python3 -m pip install -r \"$HERE/requirements.txt\"" >&2
    exit 1
fi
exec env -u PYTHONHOME PYTHONPATH="$HERE" "$PYTHON_BIN" -m jdlite "$@"
