"""In-process archive extraction through the system libarchive.

RAR and 7-Zip are proprietary formats, so no complete pure-Python decoder
exists.  libarchive ships with every mainstream Linux distribution and reads
both (RAR v4, RAR5, 7-Zip including LZMA/LZMA2, plus ZIP/ZIPX/tar), which lets
JDLite offer a RAR/7z library backend without a PyPI dependency or an external
binary.  This module wraps the read/extract part of the C API through ctypes.

Known limitation of libarchive: solid RAR archives and multi-volume sets are
refused.  The caller falls back to ``unrar``/``7zip`` for those, and reports an
actionable message when neither is installed.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import logging
import os
import stat
import threading
from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from typing import Callable

log = logging.getLogger(__name__)

ARCHIVE_EOF = 1
ARCHIVE_OK = 0
ARCHIVE_WARN = -20

# archive.h: keep timestamps and modes, never follow a symlink while writing,
# refuse ".." components, and write regular files through a temporary name.
_EXTRACT_TIME = 0x0004
_EXTRACT_PERM = 0x0002
_EXTRACT_SECURE_SYMLINKS = 0x0100
_EXTRACT_SECURE_NODOTDOT = 0x0200
_EXTRACT_SAFE_WRITES = 0x40000
_EXTRACT_FLAGS = (_EXTRACT_TIME | _EXTRACT_PERM | _EXTRACT_SECURE_SYMLINKS
                  | _EXTRACT_SECURE_NODOTDOT | _EXTRACT_SAFE_WRITES)

_BLOCK_SIZE = 256 * 1024

_REQUIRED_SYMBOLS = (
    "archive_read_new",
    "archive_read_support_filter_all",
    "archive_read_open_filename",
    "archive_read_next_header",
    "archive_read_data_block",
    "archive_read_close",
    "archive_read_free",
    "archive_entry_pathname",
    "archive_entry_set_pathname",
    "archive_entry_hardlink",
    "archive_entry_set_hardlink",
    "archive_write_disk_new",
    "archive_write_disk_set_options",
    "archive_write_header",
    "archive_write_data_block",
    "archive_write_finish_entry",
    "archive_write_close",
    "archive_write_free",
    "archive_error_string",
    "archive_version_string",
)

#: Format readers we need; a library too old for one of them still works for
#: the others, so missing names are skipped instead of disabling the backend.
_FORMAT_READERS = (
    "archive_read_support_format_zip",
    "archive_read_support_format_rar",
    "archive_read_support_format_rar5",
    "archive_read_support_format_7zip",
    "archive_read_support_format_tar",
)


class _Api:
    """Bound libarchive functions plus the readers this build supports."""

    def __init__(self, library: ctypes.CDLL, path: str) -> None:
        missing = [name for name in _REQUIRED_SYMBOLS if not hasattr(library, name)]
        if missing:
            raise OSError(f"{path} is missing {', '.join(missing)}")
        self.path = path
        self.formats = [name for name in _FORMAT_READERS if hasattr(library, name)]
        if not self.formats:
            raise OSError(f"{path} has no archive format readers")
        self._bind(library)

    def _bind(self, lib: ctypes.CDLL) -> None:
        def function(name: str, restype, argtypes):
            func = getattr(lib, name)
            func.restype = restype
            func.argtypes = argtypes
            return func

        void = ctypes.c_void_p
        self.read_new = function("archive_read_new", void, [])
        self.read_close = function("archive_read_close", ctypes.c_int, [void])
        self.read_free = function("archive_read_free", ctypes.c_int, [void])
        self.filter_all = function("archive_read_support_filter_all", ctypes.c_int, [void])
        self.open_filename = function(
            "archive_read_open_filename", ctypes.c_int,
            [void, ctypes.c_char_p, ctypes.c_size_t],
        )
        self.next_header = function(
            "archive_read_next_header", ctypes.c_int,
            [void, ctypes.POINTER(void)],
        )
        self.read_data_block = function(
            "archive_read_data_block", ctypes.c_int,
            [void, ctypes.POINTER(void), ctypes.POINTER(ctypes.c_size_t),
             ctypes.POINTER(ctypes.c_longlong)],
        )
        self.disk_new = function("archive_write_disk_new", void, [])
        self.disk_options = function(
            "archive_write_disk_set_options", ctypes.c_int, [void, ctypes.c_int],
        )
        self.write_header = function("archive_write_header", ctypes.c_int, [void, void])
        self.write_data_block = function(
            "archive_write_data_block", ctypes.c_int,
            [void, void, ctypes.c_size_t, ctypes.c_longlong],
        )
        self.finish_entry = function("archive_write_finish_entry", ctypes.c_int, [void])
        self.write_close = function("archive_write_close", ctypes.c_int, [void])
        self.write_free = function("archive_write_free", ctypes.c_int, [void])
        self.error_string = function("archive_error_string", ctypes.c_char_p, [void])
        self.entry_pathname = function("archive_entry_pathname", ctypes.c_char_p, [void])
        self.entry_set_pathname = function(
            "archive_entry_set_pathname", None, [void, ctypes.c_char_p],
        )
        self.entry_hardlink = function("archive_entry_hardlink", ctypes.c_char_p, [void])
        self.entry_set_hardlink = function(
            "archive_entry_set_hardlink", None, [void, ctypes.c_char_p],
        )
        self.version_string = function("archive_version_string", ctypes.c_char_p, [])
        self.entry_pathname_utf8 = (
            function("archive_entry_pathname_utf8", ctypes.c_char_p, [void])
            if hasattr(lib, "archive_entry_pathname_utf8") else None
        )
        self.readers = [function(name, ctypes.c_int, [void]) for name in self.formats]
        self.add_passphrase = (
            function("archive_read_add_passphrase", ctypes.c_int,
                     [void, ctypes.c_char_p])
            if hasattr(lib, "archive_read_add_passphrase") else None
        )


_lock = threading.Lock()
_api: _Api | None = None
_load_error = ""
_attempted = False


def _find_library() -> str:
    override = os.environ.get("JDLITE_LIBARCHIVE", "").strip()
    if override:
        return override
    found = ctypes.util.find_library("archive")
    if found:
        return found
    for name in ("libarchive.so.13", "libarchive.so.19", "libarchive.so"):
        try:
            ctypes.CDLL(name)
        except OSError:
            continue
        return name
    return ""


def _load() -> _Api | None:
    global _api, _load_error, _attempted
    with _lock:
        if _api is not None or _attempted:
            return _api
        _attempted = True
        path = _find_library()
        if not path:
            _load_error = "libarchive is not installed"
            return None
        try:
            _api = _Api(ctypes.CDLL(path), path)
        except (OSError, AttributeError) as exc:
            _load_error = str(exc)
            log.info("libarchive unavailable: %s", exc)
        return _api


def available() -> bool:
    return _load() is not None


def library_path() -> str:
    handle = _load()
    return handle.path if handle else ""


def version() -> str:
    handle = _load()
    if handle is None:
        return ""
    raw = handle.version_string()
    return raw.decode("ascii", "replace") if raw else ""


def unavailable_reason() -> str:
    _load()
    return _load_error


def safe_relative(name: str) -> PurePosixPath | None:
    """Return a traversal-free path, or None for absolute/``..`` entries.

    RAR files created on Windows store backslash separators; libarchive keeps
    them verbatim, so normalise before splitting.
    """
    value = (name or "").replace("\\", "/")
    if not value or value.startswith("/"):
        return None
    parts = [part for part in value.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        return None
    return PurePosixPath(*parts) if parts else PurePosixPath(".")


def _text(value: bytes | None) -> str:
    # fsdecode keeps arbitrary non-UTF-8 names byte-exact via surrogateescape.
    return os.fsdecode(value) if value else ""


def _error(lib: _Api, handle) -> str:
    message = _text(lib.error_string(handle)).strip()
    return message or "libarchive reported an unknown error"


def _entry_name(lib: _Api, entry) -> str:
    if lib.entry_pathname_utf8 is not None:
        name = _text(lib.entry_pathname_utf8(entry))
        if name:
            return name
    return _text(lib.entry_pathname(entry))


def _resolve_hardlink(name: str, root: Path) -> Path | None:
    """Resolve an archive hardlink target inside ``root``, or return None.

    libarchive resolves hardlink targets against the process working directory,
    not the extraction directory.  Rewriting the target to an absolute path is
    therefore required both for valid relative links and to keep an archive
    from aliasing a file outside the target.
    """
    relative = safe_relative(name)
    if relative is None:
        return None
    candidate = root.joinpath(*relative.parts)
    if candidate.is_symlink():
        return None
    try:
        resolved = candidate.resolve(strict=True)
        if not resolved.is_relative_to(root):
            return None
        if not stat.S_ISREG(resolved.stat().st_mode):
            return None
    except OSError:
        return None
    return resolved


def extract(path: Path | str, target: Path | str, *,
            passwords: Sequence[str] = (),
            log_line: Callable[[str], None] = lambda text: None) -> tuple[bool, str]:
    """Extract every entry of ``path`` below ``target``.  Returns (ok, message).

    The archive is read sequentially, which is what allows solid 7-Zip
    archives to be decoded.  Entry names are sanitised before the destination
    path is handed to libarchive, and libarchive's secure extraction flags
    refuse to write through symlinks or ``..`` components.
    """
    handle = _load()
    if handle is None:
        return False, unavailable_reason() or "libarchive is not available"
    lib = handle
    archive = lib.read_new()
    if not archive:
        return False, "libarchive could not allocate an archive reader"
    disk = None
    entries = 0
    root = Path(target).resolve()
    try:
        lib.filter_all(archive)
        for reader in handle.readers:
            reader(archive)
        for password in passwords:
            if password and lib.add_passphrase is not None:
                lib.add_passphrase(archive, os.fsencode(password))
        if lib.open_filename(archive, os.fsencode(str(path)), _BLOCK_SIZE) != ARCHIVE_OK:
            return False, _error(lib, archive)

        disk = lib.disk_new()
        if not disk:
            return False, "libarchive could not allocate an extraction writer"
        status = lib.disk_options(disk, _EXTRACT_FLAGS)
        if status < ARCHIVE_WARN:
            return False, _error(lib, disk) or "libarchive could not enable safe extraction"
        if status == ARCHIVE_WARN:
            log_line(f"libarchive: {_error(lib, disk)}")

        while True:
            entry = ctypes.c_void_p()
            status = lib.next_header(archive, ctypes.byref(entry))
            if status == ARCHIVE_EOF:
                break
            if status < ARCHIVE_WARN:
                return False, _error(lib, archive)
            if status == ARCHIVE_WARN:
                log_line(f"libarchive: {_error(lib, archive)}")
            name = _entry_name(lib, entry)
            relative = safe_relative(name)
            if relative is None:
                return False, f"refusing unsafe path in archive: {name!r}"
            # Use the resolved root: the configured target may itself be a
            # symlink (or live under one), and SECURE_SYMLINKS would refuse
            # writing through that symlinked path.
            destination = (os.path.join(os.fspath(root), *relative.parts)
                           if relative.parts else os.fspath(root))
            lib.entry_set_pathname(entry, os.fsencode(destination))

            hardlink = _text(lib.entry_hardlink(entry))
            if hardlink:
                resolved = _resolve_hardlink(hardlink, root)
                if resolved is None:
                    return False, f"refusing unsafe hardlink in archive: {hardlink!r}"
                lib.entry_set_hardlink(entry, os.fsencode(str(resolved)))

            status = lib.write_header(disk, entry)
            if status < ARCHIVE_WARN:
                return False, _error(lib, disk) or f"cannot create {relative}"
            if status == ARCHIVE_WARN:
                log_line(f"libarchive: {relative}: {_error(lib, disk)}")

            buffer = ctypes.c_void_p()
            size = ctypes.c_size_t()
            offset = ctypes.c_longlong()
            while True:
                status = lib.read_data_block(
                    archive, ctypes.byref(buffer), ctypes.byref(size),
                    ctypes.byref(offset),
                )
                if status == ARCHIVE_EOF:
                    break
                if status < ARCHIVE_WARN:
                    return False, _error(lib, archive)
                if size.value and lib.write_data_block(
                        disk, buffer, size, offset) < ARCHIVE_WARN:
                    return False, _error(lib, disk) or f"cannot write {relative}"

            if lib.finish_entry(disk) < ARCHIVE_WARN:
                return False, _error(lib, disk) or f"cannot finish {relative}"
            entries += 1
    finally:
        if disk:
            lib.write_close(disk)
            lib.write_free(disk)
        lib.read_close(archive)
        lib.read_free(archive)

    log_line(f"libarchive: extracted {entries} entr{'y' if entries == 1 else 'ies'} "
             f"from {Path(path).name}")
    return True, ""


__all__ = ["available", "extract", "library_path", "safe_relative",
           "unavailable_reason", "version"]
