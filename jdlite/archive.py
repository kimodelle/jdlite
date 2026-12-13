"""Archive extraction after a download finishes (libarchive, unzip/unrar/7z/tar).

The external tools are tried first where they are installed (``unrar`` for RAR,
``7zip`` for 7z and split ``.001`` volumes, ``unzip`` for ZIP, ``tar`` for
tarballs) because they also cover solid RAR archives and multi-volume sets.
The system libarchive through :mod:`jdlite.libarchive` is the in-process
fallback: it decodes RAR3, RAR5, 7z (LZMA/LZMA2) and ZIPX without a Python
dependency or an external program, and makes those formats work when no tool is
installed.

A multi-volume set is one archive split over several downloads: the manager
extracts it once, after its last volume arrives, and names the output folder
after the set rather than after whichever volume finished first (see
:func:`set_name` and :func:`volume_key`).
"""
from __future__ import annotations

import bz2
import gzip
import logging
import lzma
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import zipfile
from collections.abc import Sequence
from pathlib import Path
from typing import Callable

from . import libarchive

log = logging.getLogger(__name__)

ARCHIVE_SUFFIXES = (".zip", ".zipx", ".rar", ".7z", ".tar", ".tgz", ".tbz2", ".txz",
                    ".tar.gz", ".tar.bz2", ".tar.xz", ".gz", ".bz2", ".xz", ".001", ".002")

#: External extractors, in report order.  ``7zip`` stands for the capability
#: and is resolved through its ``7z``/``7za``/``7zz`` binary names.
TOOLS = ("unzip", "unrar", "7zip", "tar")

#: Single-stream compressors and the tar variants that use them.
STREAM_SUFFIXES = (".gz", ".bz2", ".xz")
TAR_SUFFIXES = (".tar", ".gz", ".bz2", ".xz", ".tgz", ".tbz2", ".txz",
                ".tar.gz", ".tar.bz2", ".tar.xz")


def archive_suffix(path: Path) -> str:
    name = path.name.lower()
    for suffix in sorted(ARCHIVE_SUFFIXES, key=len, reverse=True):
        if name.endswith(suffix):
            return suffix
    return ""


def is_archive(path: Path | str) -> bool:
    return bool(archive_suffix(Path(path)))


def tools_report() -> dict[str, str]:
    """Map extractor name -> path (empty string when missing)."""
    report: dict[str, str] = {}
    for tool in TOOLS:
        report[tool] = _seven_zip() if tool == "7zip" else (shutil.which(tool) or "")
    return report


def library_available() -> bool:
    return libarchive.available()


def library_report() -> str:
    """One line describing the in-process RAR/7z backend, for --check/Settings."""
    if not libarchive.available():
        reason = libarchive.unavailable_reason()
        return f"not available ({reason})" if reason else "not available"
    version = libarchive.version().removeprefix("libarchive ").strip()
    return f"{version}  ({libarchive.library_path()})"


def _seven_zip(rar: bool = False) -> str:
    """Path of a 7-Zip binary; ``rar`` requires the RAR-capable build.

    The reduced ``7za`` build decodes 7z and zip but not RAR, so offering it
    for a RAR set would blame the archive for a missing codec.
    """
    for name in (("7z", "7zz") if rar else ("7z", "7za", "7zz")):
        found = shutil.which(name)
        if found:
            return found
    return ""


def rar_tool_installed() -> bool:
    """True when ``unrar`` or a RAR-capable 7-Zip build is installed."""
    return bool(shutil.which("unrar") or _seven_zip(rar=True))


def _redact_command(command: list[str]) -> list[str]:
    """Hide password arguments from debug logs."""
    redacted: list[str] = []
    hide_next = False
    for argument in command:
        if hide_next:
            redacted.append("***")
            hide_next = False
        elif argument in ("-P", "-p"):
            redacted.append(argument)
            hide_next = True
        elif argument.startswith(("-P", "-p")) and len(argument) > 2:
            redacted.append(argument[:2] + "***")
        else:
            redacted.append(argument)
    return redacted


def _run(command: list[str], log_line: Callable[[str], None]) -> tuple[bool, str]:
    log.debug("extract: %s", " ".join(_redact_command(command)))
    try:
        process = subprocess.run(
            command, capture_output=True, text=True, timeout=6 * 3600,
            stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)
    output = (process.stdout or "") + (process.stderr or "")
    for line in output.splitlines()[-40:]:
        if line.strip():
            log_line(line.strip())
    if process.returncode != 0:
        tail = (output.strip().splitlines() or [f"exit code {process.returncode}"])[-1]
        return False, tail
    return True, ""


def _extract_single_stream(path: Path, target: Path, log_line) -> tuple[bool, str]:
    opener = {".gz": gzip.open, ".bz2": bz2.open, ".xz": lzma.open}.get(archive_suffix(path))
    if opener is None or not path.name.lower().endswith((".gz", ".bz2", ".xz")):
        return False, "unsupported compression"
    if path.name.lower().endswith((".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz")):
        return False, "tar archive"
    name = path.name[: -len(archive_suffix(path))]
    try:
        with opener(path, "rb") as source, open(target / name, "wb") as destination:
            shutil.copyfileobj(source, destination, 1024 * 1024)
        return True, ""
    except (OSError, EOFError) as exc:
        return False, str(exc)


def _libarchive_extract(path: Path, target: Path, log_line,
                        passwords: Sequence[str] = ()) -> tuple[bool, str]:
    ok, message = libarchive.extract(path, target, passwords=passwords,
                                     log_line=log_line)
    if ok:
        return True, ""
    text = message.strip() or "libarchive could not extract the archive"
    lowered = text.lower()
    if "solid" in lowered:
        if rar_tool_installed():
            text += " — solid RAR needs a working unrar or 7zip"
        else:
            text += " — install unrar or 7zip for solid RAR archives"
    elif any(word in lowered for word in ("passphrase", "password", "encrypted")):
        if passwords:
            text += " — no configured archive password matched"
        else:
            text += " — add the password to the archive password list"
    return False, text


def _first_error(errors: list[str], fallback: str) -> str:
    # A backend that names a password or corruption problem is more useful
    # than a bare "exit code 82" or unzip's failed-extension search.
    markers = ("passphrase", "password", "encrypted", "truncated", "corrupt",
               "unexpected end", "data error", "not a valid", "invalid")
    for message in errors:
        lowered = message.lower()
        if any(marker in lowered for marker in markers):
            return message.strip()
    for message in errors:
        if message.strip():
            return message.strip()
    return fallback


def _attempt_backends(attempts: list[Callable[[], tuple[bool, str]]],
                      fallback: str) -> tuple[bool, str]:
    """Try backends in order; return the first success or the first error."""
    errors: list[str] = []
    for attempt in attempts:
        ok, message = attempt()
        if ok:
            return True, ""
        if message.strip():
            errors.append(message.strip())
    return False, _first_error(errors, fallback)


def _password_values(passwords: Sequence[str]) -> list[str]:
    """Passwords in order; an empty entry means "try without a password"."""
    values = [password for password in passwords if password]
    return values or [""]


def _password_hint(message: str, passwords: Sequence[str]) -> str:
    if not passwords:
        return message
    return f"{message} — tried {len(passwords)} configured password(s)"


def _safe_entry(name: str) -> bool:
    value = (name or "").replace("\\", "/")
    if not value or value.startswith("/"):
        return False
    return all(part != ".." for part in value.split("/"))


def _move_staged(staging: Path, target: Path) -> tuple[bool, str]:
    """Move a successful no-subfolder extraction into place without merging."""
    try:
        children = list(staging.iterdir())
    except OSError as exc:
        return False, f"cannot read staged extraction: {exc}"
    for child in children:
        if (target / child.name).exists() or (target / child.name).is_symlink():
            return False, f"extraction would overwrite existing path: {child.name}"
    moved: list[Path] = []
    try:
        target.mkdir(parents=True, exist_ok=True)
        for child in children:
            destination = target / child.name
            shutil.move(str(child), str(destination))
            moved.append(destination)
    except OSError as exc:
        for destination in moved:
            if destination.is_dir():
                shutil.rmtree(destination, ignore_errors=True)
            else:
                destination.unlink(missing_ok=True)
        return False, f"cannot move extracted files into {target.name}: {exc}"
    return True, ""


def _unsafe_entry(path: Path, suffix: str) -> str:
    """Return an unsafe ZIP/tar entry name, or an empty string.

    The external tools are trusted only after the archive's names have been
    checked; libarchive has its own secure flags for formats it reads.
    """
    try:
        if suffix in (".zip", ".zipx"):
            with zipfile.ZipFile(path) as archive:
                for info in archive.infolist():
                    mode = info.external_attr >> 16
                    if stat.S_ISLNK(mode) or not _safe_entry(info.filename):
                        return info.filename
        elif suffix in TAR_SUFFIXES:
            with tarfile.open(path, "r:*") as archive:
                for member in archive.getmembers():
                    if member.issym() or member.islnk():
                        if not _safe_entry(member.linkname):
                            return member.name
                    if not _safe_entry(member.name):
                        return member.name
    except Exception:
        # Corrupt or encrypted formats are reported by the extraction backend;
        # preflight must never be the exception that wedges the worker.
        return ""
    return ""


#: ``show.part02.rar`` — RAR's numbered multi-volume naming.
_PART_VOLUME = re.compile(r"^(?P<stem>.+?)\.part(?P<num>\d+)\.rar$", re.IGNORECASE)
#: ``show.r00`` — RAR's older naming, where ``show.rar`` is the first volume.
_OLD_VOLUME = re.compile(r"^(?P<stem>.+?)\.r(?P<num>\d{2,3})$", re.IGNORECASE)
#: ``show.7z.001`` / ``show.001`` — the split-volume naming used by 7-Zip.
_SPLIT_VOLUME = re.compile(r"^(?P<stem>.+?)\.(?P<num>\d{3,})$")
#: The `` (1)`` suffix a second download of the same name gets.
_COLLISION = re.compile(r"^(?P<base>.+?)(?P<suffix> \(\d+\))(?P<ext>\.[^.]+)$")


def volume_number(name: str) -> int | None:
    """1-based part number encoded in a split/multi-volume file name."""
    match = _PART_VOLUME.match(name)
    if match:
        return int(match["num"])
    match = _OLD_VOLUME.match(name)
    if match:
        return int(match["num"]) + 2  # .r00 is the second volume
    match = _SPLIT_VOLUME.match(name)
    if match:
        return int(match["num"])
    return None


def _split_stem(name: str) -> str | None:
    """Set basename for a ``<archive>.NNN`` or ``<name>.001`` split volume."""
    match = _SPLIT_VOLUME.match(name)
    if match is None:
        return None
    stem = match["stem"]
    inner = archive_suffix(Path(stem))
    if inner:
        return stem[: -len(inner)] if len(stem) > len(inner) else stem
    return stem if name.lower().endswith((".001", ".002")) else None


def set_name(path: Path | str) -> str:
    """Name of the set ``path`` belongs to, used for its output folder.

    Every volume of ``show.part1.rar`` / ``show.r00`` / ``show.7z.001`` /
    ``show.001`` names the set ``show``, so it extracts into one ``show/``
    folder instead of a folder named after the volume that finished first.
    """
    path = Path(path)
    name = path.name
    for pattern in (_PART_VOLUME, _OLD_VOLUME):
        match = pattern.match(name)
        if match:
            return match["stem"]
    stem = _split_stem(name)
    if stem is not None:
        return stem
    suffix = archive_suffix(path)
    return name[: -len(suffix)] if suffix else name


def volume_key(path: Path | str) -> tuple[str, str] | None:
    """Identity of the multi-volume set ``path`` belongs to, or ``None``.

    Queued files with the same key in the same directory are one set; their
    arrival order decides when the set may be extracted.
    """
    name = Path(path).name
    match = _PART_VOLUME.match(name)
    if match:
        return match["stem"].casefold(), "rar-part"
    match = _OLD_VOLUME.match(name)
    if match:
        return match["stem"].casefold(), "rar"
    match = _SPLIT_VOLUME.match(name)
    if match:
        return match["stem"].casefold(), "split"
    if archive_suffix(Path(name)) == ".rar":
        # ``show.rar`` may be the first volume of the ``show.r00`` style set.
        return name[: -len(".rar")].casefold(), "rar"
    return None


def _collision_parts(name: str) -> tuple[str, str]:
    """``name`` without a collision suffix, and the suffix itself."""
    match = _COLLISION.match(name)
    if match is None:
        return name, ""
    return match["base"] + match["ext"], match["suffix"]


def _volume_part(name: str) -> tuple[tuple[str, str], int] | None:
    """Set identity and 1-based part number of a file name, or ``None``."""
    plain, _suffix = _collision_parts(name)
    key = volume_key(plain)
    if key is None:
        return None
    number = volume_number(plain)
    # A plain ``show.rar`` is the first volume of a ``show.r00``-style set.
    return key, 1 if number is None else number


def _part_width(name: str) -> int | None:
    """Digit width of a volume's part number, or ``None``."""
    plain, _suffix = _collision_parts(name)
    match = (_PART_VOLUME.match(plain) or _OLD_VOLUME.match(plain)
             or _SPLIT_VOLUME.match(plain))
    return len(match["num"]) if match else None


def _formatted(value: int, width: int | None, minimum: int = 1) -> str:
    """``value`` zero-padded to ``width``, or at least to ``minimum`` digits."""
    return str(value).zfill(width or minimum)


def _part_name(template: str, number: int, width: int | None = None) -> str:
    """Name of part ``number`` in the spelling of the ``template`` file.

    A uniform digit width across the set means the names are zero-padded, so
    the gap is padded the same way; mixed widths mean they are not.
    """
    plain, suffix = _collision_parts(template)
    match = _PART_VOLUME.match(plain) or _SPLIT_VOLUME.match(plain)
    if match:
        start, end = match.span("num")
        name = plain[:start] + _formatted(number, width) + plain[end:]
    else:
        match = _OLD_VOLUME.match(plain)
        if match is None:
            return template
        if number == 1:
            name = f"{match['stem']}.rar"
        else:
            start, end = match.span("num")
            name = plain[:start] + _formatted(number - 2, width, 2) + plain[end:]
    if suffix:
        stem, _dot, extension = name.rpartition(".")
        name = f"{stem}{suffix}.{extension}"
    return name


def _set_volumes(path: Path) -> dict[int, Path]:
    """Volumes of ``path``'s set that are on disk, keyed by 1-based part.

    The folder is scanned rather than names being rebuilt, so the spelling,
    case and collision suffixes of the files on disk are respected.  A lone
    ``show.rar`` is a single archive, not an incomplete set, and returns an
    empty mapping.
    """
    found = _volume_part(path.name)
    if found is None:
        return {}
    key, number = found
    present: dict[int, Path] = {number: path}
    try:
        entries = list(path.parent.iterdir())
    except OSError:
        entries = []
    for entry in entries:
        if entry.name == path.name or not entry.is_file():
            continue
        other = _volume_part(entry.name)
        if other is None or other[0] != key:
            continue
        present.setdefault(other[1], entry)
    plain, _suffix = _collision_parts(path.name)
    if volume_number(plain) is None and len(present) < 2:
        return {}
    return present


def _missing_volume(present: dict[int, Path]) -> str:
    """Name of the first absent part of the set, or ``""`` when it is whole."""
    if not present:
        return ""
    previous = 0
    for number in sorted(present):
        if number > previous + 1:
            break
        previous = number
    else:
        return ""
    widths = {_part_width(entry.name) for entry in present.values()} - {None}
    width = widths.pop() if len(widths) == 1 else None
    return _part_name(present[max(present)].name, previous + 1, width)


def _volume_hint(path: Path, *, tool_installed: bool, needs: str = "",
                 message: str = "") -> str:
    """Explain a multi-volume failure: a missing volume or a missing tool."""
    if any(word in message.lower() for word in ("passphrase", "password", "encrypted")):
        # The archive is locked, not incomplete; the password message stands.
        return ""
    present = _set_volumes(path)
    missing = _missing_volume(present)
    if missing:
        text = f" — {missing} is missing from the set"
        if not tool_installed and needs:
            text += f"; {needs}"
        return text
    if not present:
        return ""
    if tool_installed:
        return " — a volume of the set is missing or damaged"
    return f" — {needs}" if needs else ""


def _extract_into(path: Path, suffix: str, target: Path, log_line,
                   passwords: Sequence[str] = ()) -> tuple[bool, str]:
    if suffix in STREAM_SUFFIXES and not path.name.lower().endswith(
            (".tar.gz", ".tar.bz2", ".tar.xz", ".tgz", ".tbz2", ".txz")):
        return _extract_single_stream(path, target, log_line)

    if suffix in TAR_SUFFIXES:
        if shutil.which("tar"):
            return _run(["tar", "-xf", str(path), "-C", str(target)], log_line)
        if libarchive.available():
            return _libarchive_extract(path, target, log_line)
        return False, "tar is not installed"

    values = _password_values(passwords)

    if suffix in (".zip", ".zipx"):
        attempts: list[Callable[[], tuple[bool, str]]] = []
        unzip_path = shutil.which("unzip") if suffix == ".zip" else ""
        seven = _seven_zip()
        for password in values:
            if unzip_path:
                command = [unzip_path, "-o", "-q"]
                # An empty password stops unzip from asking on the terminal.
                command += ["-P", password]
                command += [str(path), "-d", str(target)]
                attempts.append(lambda command=command: _run(command, log_line))
            if seven:
                command = [seven, "x", "-y", f"-o{target}"]
                command.append(f"-p{password}" if password else "-p")
                command.append(str(path))
                attempts.append(lambda command=command: _run(command, log_line))
        if libarchive.available():
            attempts.append(lambda: _libarchive_extract(
                path, target, log_line, passwords))
        fallback = ("ZIPX extraction needs libarchive or 7zip" if suffix == ".zipx"
                    else "unzip is not installed")
        ok, message = _attempt_backends(attempts, fallback)
        return ok, _password_hint(message, passwords) if not ok else message

    if suffix == ".rar":
        attempts = []
        unrar = shutil.which("unrar")
        seven = _seven_zip(rar=True)
        for password in values:
            if unrar:
                command = [unrar, "x", "-o+", "-idq",
                           f"-p{password}" if password else "-p-",
                           str(path), str(target) + "/"]
                attempts.append(lambda command=command: _run(command, log_line))
            if seven:
                command = [seven, "x", "-y", f"-o{target}"]
                command.append(f"-p{password}" if password else "-p")
                command.append(str(path))
                attempts.append(lambda command=command: _run(command, log_line))
        if libarchive.available():
            attempts.append(lambda: _libarchive_extract(
                path, target, log_line, passwords))
        ok, message = _attempt_backends(attempts, "unrar is not installed")
        if not ok:
            message = _password_hint(message, passwords)
            message += _volume_hint(
                path,
                tool_installed=rar_tool_installed(),
                needs="multi-volume RAR needs unrar or 7zip",
                message=message,
            )
        return ok, message

    if suffix == ".7z":
        attempts = []
        seven = _seven_zip()
        for password in values:
            if seven:
                command = [seven, "x", "-y", f"-o{target}"]
                command.append(f"-p{password}" if password else "-p")
                command.append(str(path))
                attempts.append(lambda command=command: _run(command, log_line))
        if libarchive.available():
            attempts.append(lambda: _libarchive_extract(
                path, target, log_line, passwords))
        ok, message = _attempt_backends(attempts, "7-Zip is not installed")
        return ok, _password_hint(message, passwords) if not ok else message

    if suffix in (".001", ".002"):
        seven = _seven_zip()
        if seven:
            for password in values:
                command = [seven, "x", "-y", f"-o{target}"]
                command.append(f"-p{password}" if password else "-p")
                command.append(str(path))
                ok, message = _run(command, log_line)
                if ok:
                    return True, ""
            message += _volume_hint(path, tool_installed=True, message=message)
            return False, _password_hint(message, passwords)
        message = "7-Zip is not installed (split volumes need it)"
        return False, message + _volume_hint(path, tool_installed=False, message=message)

    return False, f"unsupported archive type {suffix}"


def extract_archive(path: Path, *, subfolder: bool = True, target_name: str = "",
                    target_dir: Path | str | None = None,
                    passwords: Sequence[str] = (),
                    log_line: Callable[[str], None] = lambda text: None) -> tuple[bool, str]:
    """Extract ``path``, optionally below ``target_dir``.  Returns (ok, message).

    ``target_name`` overrides the folder name: the manager passes the set's
    name from the request when a renamed destination would name it wrongly.
    Empty ``target_dir`` keeps the historical location beside the archive.
    """
    suffix = archive_suffix(path)
    if not suffix:
        return False, "not an archive"
    unsafe = _unsafe_entry(path, suffix)
    if unsafe:
        return False, f"refusing unsafe path in archive: {unsafe!r}"
    base = (Path(str(target_dir).strip()).expanduser()
            if target_dir and str(target_dir).strip() else path.parent)
    target = base / (target_name or set_name(path)) if subfolder else base
    created_base = not base.exists()
    empty_before = False
    if subfolder and target.exists():
        try:
            if not target.is_dir():
                return False, f"extraction target is not a folder: {target}"
            empty_before = not any(target.iterdir())
            if not empty_before:
                return False, f"extraction target already exists: {target.name}"
        except OSError as exc:
            return False, f"cannot inspect {target}: {exc}"

    staging: Path | None = None
    created_target = False
    if not subfolder:
        # Source-folder mode writes beside existing downloads. Stage the whole
        # extraction so a wrong password or a collision cannot leave partial
        # output in the user's folder.
        try:
            base.mkdir(parents=True, exist_ok=True)
            staging = Path(tempfile.mkdtemp(prefix=".jdlite-extract-", dir=base))
        except OSError as exc:
            return False, f"cannot create extraction staging folder in {base.name}: {exc}"
        extraction_target = staging
    else:
        created_target = not target.exists()
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return False, f"cannot create {target.name}: {exc}"
        extraction_target = target

    try:
        ok, message = _extract_into(
            path, suffix, extraction_target, log_line, passwords)
        if ok and staging is not None:
            ok, message = _move_staged(staging, target)
    except Exception as exc:
        # The public API always returns a result; corrupted streams and
        # backend surprises must not escape with a half-created target.
        ok = False
        message = f"unexpected extraction error: {exc}"

    if not ok:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)
        elif subfolder:
            # A half-written output would block a retry after the missing backend
            # is installed: the manager treats an existing target as extracted.
            # Do not delete a pre-existing folder that held unrelated files.
            try:
                empty = not any(target.iterdir())
            except OSError:
                empty = False
            if created_target or empty_before or empty:
                shutil.rmtree(target, ignore_errors=True)
        if created_base:
            try:
                if base.is_dir() and not any(base.iterdir()):
                    base.rmdir()
            except OSError:
                pass
    elif staging is not None:
        shutil.rmtree(staging, ignore_errors=True)
    return ok, message


def is_first_volume(path: Path) -> bool:
    """True unless ``path`` is a follow-up part of a multi-volume archive."""
    number = volume_number(path.name)
    return number is None or number == 1


def missing_tool_packages() -> list[str]:
    """Package names that would add extraction capability beyond libarchive."""
    report = tools_report()
    seven = _seven_zip()
    library = libarchive.available()
    missing: list[str] = []
    if not (report["unzip"] or seven or library):
        missing.append("unzip")
    if not rar_tool_installed():
        # libarchive covers regular RAR3/RAR5; unrar adds solid + volumes.
        missing.append("unrar")
    if not seven:
        # Split .001 volumes and a fallback for archives libarchive refuses.
        missing.append("7zip")
    return missing


__all__ = ["ARCHIVE_SUFFIXES", "archive_suffix", "extract_archive", "is_archive",
           "is_first_volume", "library_available", "library_report",
           "missing_tool_packages", "rar_tool_installed", "set_name", "tools_report",
           "volume_key"]
