#!/usr/bin/env bash
# Install JDLite for the current user:
#   ./install.sh              install the current version
#   ./install.sh --version    print the version that would be installed
#   ./install.sh --uninstall  remove it again
set -euo pipefail

HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
BIN_DIR="$HOME/.local/bin"
DESKTOP_DIR="$DATA_HOME/applications"
ICON_DIR="$DATA_HOME/icons/hicolor/scalable/apps"

app_metadata() {
    ( cd -- "$HERE" && \
      PYTHONPATH="$HERE${PYTHONPATH:+:$PYTHONPATH}" \
      python3 -c 'from jdlite import APP_ID, APP_NAME, APP_TITLE, APP_VERSION
print("\t".join((APP_ID, APP_NAME, APP_TITLE, APP_VERSION)))' )
}

usage() {
    cat <<'EOF'
Install JDLite for the current user:
  ./install.sh              install the current version
  ./install.sh --version    print the version that would be installed
  ./install.sh --uninstall  remove it again
EOF
}

case "${1:-}" in
    --help|-h)
        usage
        exit 0
        ;;
    --version)
        META="$(app_metadata)"
        IFS=$'\t' read -r APP_ID APP_NAME APP_TITLE VERSION <<< "$META"
        printf '%s %s\n' "$APP_TITLE" "$VERSION"
        exit 0
        ;;
    --uninstall|"")
        ;;
    *)
        echo "error: unknown option: $1" >&2
        usage >&2
        exit 2
        ;;
esac

META="$(app_metadata)"
IFS=$'\t' read -r APP_ID APP_NAME APP_TITLE VERSION <<< "$META"
case "$APP_ID" in
    ""|*[!A-Za-z0-9._-]*) echo "error: invalid application ID." >&2; exit 1 ;;
esac
case "$APP_NAME" in
    ""|*[!A-Za-z0-9_-]*) echo "error: invalid application name." >&2; exit 1 ;;
esac
if [ -z "$VERSION" ]; then
    echo "error: could not read the JDLite version." >&2
    exit 1
fi

APP_DIR="$DATA_HOME/$APP_NAME"
LAUNCHER="$BIN_DIR/$APP_NAME"
DESKTOP_FILE="$DESKTOP_DIR/$APP_ID.desktop"
ICON_FILE="$ICON_DIR/$APP_ID.svg"

if [ "${1:-}" = "--uninstall" ]; then
    rm -rf -- "$APP_DIR"
    rm -f -- "$LAUNCHER" "$DESKTOP_FILE" "$ICON_FILE"
    # Clean up the pre-app-ID names as well.
    rm -f -- "$DESKTOP_DIR/jdlite.desktop" "$ICON_DIR/jdlite.svg"
    if command -v update-desktop-database >/dev/null 2>&1; then
        update-desktop-database "$DESKTOP_DIR" 2>/dev/null || true
    fi
    echo "$APP_TITLE removed from $APP_DIR"
    exit 0
fi

PYTHON_BIN=""
FALLBACK_PYTHON=""
for candidate in /usr/bin/python3 "$(command -v python3 2>/dev/null || true)"; do
    [ -n "$candidate" ] || continue
    [ -x "$candidate" ] || continue
    if "$candidate" -E -c 'import PyQt6.QtWidgets' >/dev/null 2>&1; then
        if "$candidate" -E -c 'import PyQt6.QtWebEngineWidgets' >/dev/null 2>&1; then
            PYTHON_BIN="$candidate"
            break
        fi
        [ -n "$FALLBACK_PYTHON" ] || FALLBACK_PYTHON="$candidate"
    fi
done
[ -n "$PYTHON_BIN" ] || PYTHON_BIN="$FALLBACK_PYTHON"
if [ -z "$PYTHON_BIN" ]; then
    echo "error: PyQt6 is required." >&2
    echo "  Debian/Ubuntu/Linux Mint: sudo apt install python3-pyqt6" >&2
    echo "  Artix/Arch: sudo pacman -S python-pyqt6" >&2
    echo "  Virtual environment: python3 -m pip install -r \"$HERE/requirements.txt\"" >&2
    exit 1
fi

if ! "$PYTHON_BIN" -E -c 'import PyQt6.QtWebEngineWidgets' >/dev/null 2>&1; then
    echo "note: PyQt6-WebEngine was not found; hCaptcha pages will use the system browser." >&2
    echo "  Debian/Ubuntu/Linux Mint: sudo apt install python3-pyqt6.qtwebengine" >&2
    echo "  Artix/Arch: sudo pacman -S python-pyqt6-webengine" >&2
    echo "  Virtual environment: python3 -m pip install -r \"$HERE/requirements.txt\"" >&2
fi

if ! "$PYTHON_BIN" -E -c 'import ctypes.util,sys; sys.exit(0 if ctypes.util.find_library("archive") else 1)' \
        >/dev/null 2>&1; then
    echo "note: libarchive was not found; RAR/7z extraction needs libarchive," >&2
    echo "      unrar or 7zip (see the README)." >&2
fi

mkdir -p -- "$APP_DIR" "$BIN_DIR" "$DESKTOP_DIR" "$ICON_DIR"
rm -rf -- "$APP_DIR/jdlite"
cp -a -- "$HERE/jdlite" "$APP_DIR/jdlite"
find "$APP_DIR/jdlite" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
install -m 755 -- "$HERE/packaging/launch.py" "$APP_DIR/launch.py"
printf '%s\n' "$VERSION" > "$APP_DIR/VERSION"
install -m 644 -- "$HERE/docs/LLM.md" "$APP_DIR/LLM.md"
install -m 644 -- "$HERE/requirements.txt" "$APP_DIR/requirements.txt"
install -m 644 -- "$HERE/assets/jdlite.svg" "$ICON_FILE"
# Remove the menu item installed by older copies of this script.
rm -f -- "$DESKTOP_DIR/jdlite.desktop" "$ICON_DIR/jdlite.svg"

printf '#!/usr/bin/env bash\nexec "%s" -E "%s" "$@"\n' \
    "$PYTHON_BIN" "$APP_DIR/launch.py" > "$LAUNCHER"
chmod 755 -- "$LAUNCHER"

cat > "$DESKTOP_FILE" <<EOF
[Desktop Entry]
Type=Application
Version=1.0
Name=$APP_TITLE
GenericName=Download Manager
Comment=Native Qt download manager with LinkGrabber
Exec="$LAUNCHER" %U
Icon=$ICON_FILE
Terminal=false
Categories=Network;FileTransfer;Qt;
Keywords=download;downloader;jdownloader;youtube;linkgrabber;manager;
StartupNotify=true
StartupWMClass=$APP_NAME
X-JDLite-Version=$VERSION
EOF

if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "$DESKTOP_DIR" 2>/dev/null || true
fi

echo "Installed $APP_TITLE $VERSION:"
echo "  application  $APP_DIR"
echo "  LLM guide    $APP_DIR/LLM.md"
echo "  launcher     $LAUNCHER"
echo "  desktop file $DESKTOP_FILE"
case ":$PATH:" in
    *":$BIN_DIR:"*) ;;
    *) echo; echo "note: $BIN_DIR is not in PATH; add it to run '$APP_NAME' from a terminal." ;;
esac
echo
echo "Check the optional helpers with:  $APP_NAME --check"
