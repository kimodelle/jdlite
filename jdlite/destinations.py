"""Shared package-destination rules.

Both the LinkGrabber merge check and the download manager must agree on what a
package's destination actually is; otherwise two default folders can look
equal as empty strings while pointing at different package-name folders.
"""
from __future__ import annotations

from pathlib import Path

from .net import sanitize_filename


def _expanded(folder: str) -> tuple[Path | None, str]:
    value = (folder or "").strip()
    if not value:
        return None, ""
    try:
        path = Path(value).expanduser()
    except (OSError, RuntimeError, ValueError):
        return None, "The download folder could not be resolved."
    if any(part == ".." for part in path.parts):
        return None, "A download folder cannot contain '..'."
    return path, ""


def resolve_folder(folder: str) -> tuple[str, str]:
    """Return ``(normalised_folder, error)`` in one expansion pass."""
    path, error = _expanded(folder)
    if error:
        return "", error
    if path is None:
        return "", ""
    if path.is_absolute():
        return str(path), ""
    if path == Path("."):
        return "", ""
    return str(path), ""


def folder_error(folder: str) -> str:
    """Return a user-facing error for an invalid folder, or an empty string."""
    return resolve_folder(folder)[1]


def normalise_folder(folder: str) -> str:
    """Canonical safe folder: absolute stays absolute, relative stays relative."""
    return resolve_folder(folder)[0]


def effective_folder(name: str, folder: str, *, folder_per_package: bool) -> str:
    """The destination a package will actually use, including the default."""
    normalised = normalise_folder(folder)
    if normalised:
        return normalised
    return sanitize_filename(name, "package") if folder_per_package else ""


__all__ = ["effective_folder", "folder_error", "normalise_folder", "resolve_folder"]
