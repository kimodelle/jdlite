"""yt-dlp destination artifact naming.

A merged yt-dlp download may leave completed per-format files beside the
reserved output name.  Rename refusal and delete-with-files must use exactly
the same predicate, so both go through :func:`download_artifacts`.

Temporary files always live beside the final destination.  :func:`partial_artifacts`
names only the unfinished files (partial data, resume maps, yt-dlp state) so
list removal can discard them without touching a finished payload.
"""
from __future__ import annotations

import re
from pathlib import Path

# yt-dlp prefixes a merged download's format file with ``f`` plus the
# sanitized format id.  Match numeric/duplicate ids and the common
# URL/container id families, but not ordinary names such as report.final.mp4.
COMPLETED_FORMAT = re.compile(
    r"f(?:\d+(?:-\d+)*|(?:hls|dash|http|https|m3u8|mp4|webm)-"
    r"(?:\d{3,4}p(?:\d+)?|\d+x\d+|audio|video))")
MEDIA_EXTENSIONS = frozenset({
    "3gp", "aac", "ass", "avi", "flac", "m4a", "m4s", "m4v", "mkv",
    "mov", "mp3", "mp4", "oga", "ogg", "opus", "srt", "ts", "vtt",
    "wav", "webm",
})

#: Direct suffix sidecars: HTTP partial + resume map, yt-dlp state, temp data.
DIRECT_PARTIAL_SUFFIXES = (
    ".part",
    ".part.json",
    ".part.json.tmp",
    ".ytdl",
    ".temp",
)

_PART_TAIL = re.compile(
    r"^\.(?:part(?:\.json(?:\.tmp)?)?(?:-Frag\d+)?|ytdl|temp)$")


def _part_tail(tail: str) -> bool:
    return bool(_PART_TAIL.fullmatch(tail))


def _read_directory(directory: Path) -> list[Path]:
    """List one folder; a missing or unreadable folder is simply empty."""
    try:
        return list(directory.iterdir())
    except OSError:
        return []


def _directory_entries(directory: Path,
                       cache: dict[Path, list[Path]] | None = None) -> list[Path]:
    """Folder entries, optionally shared by one protection or cleanup pass."""
    if cache is not None and directory in cache:
        return cache[directory]
    entries = _read_directory(directory)
    if cache is not None:
        cache[directory] = entries
    return entries


def _ytdlp_sibling_partials(base: Path,
                            cache: dict[Path, list[Path]] | None = None) -> list[Path]:
    """Temp files yt-dlp names after the destination's stem or name.

    Only known format/ext shapes match, so an unrelated ``watch.extra.part``
    is not claimed by a link named ``watch``.
    """
    found: list[Path] = []
    has_suffix = bool(base.suffix)
    prefix = base.stem if has_suffix else base.name
    for entry in _directory_entries(base.parent, cache):
        name = entry.name
        if not name.startswith(prefix + "."):
            continue
        parts = name[len(prefix) + 1:].split(".")
        if has_suffix:
            # movie.mp4 -> movie.f137.mp4.part / movie.fhls-720p.mp4.ytdl
            if len(parts) < 3:
                continue
            format_id, extension = parts[0], parts[1].lower()
            tail = "." + ".".join(parts[2:])
            if (COMPLETED_FORMAT.fullmatch(format_id)
                    and extension in MEDIA_EXTENSIONS and _part_tail(tail)):
                found.append(entry)
        else:
            # watch -> watch.mp4.part / watch.f137.mp4.part / watch.mp4.ytdl
            if len(parts) == 2:
                extension, tail = parts[0].lower(), "." + parts[1]
                if extension in MEDIA_EXTENSIONS and _part_tail(tail):
                    found.append(entry)
            elif len(parts) >= 3:
                format_id, extension = parts[0], parts[1].lower()
                tail = "." + ".".join(parts[2:])
                if (COMPLETED_FORMAT.fullmatch(format_id)
                        and extension in MEDIA_EXTENSIONS and _part_tail(tail)):
                    found.append(entry)
    return found


def completed_streams(base: Path,
                      cache: dict[Path, list[Path]] | None = None) -> list[Path]:
    """Return completed yt-dlp format files belonging to *base*."""
    stem = base.stem if base.suffix else base.name
    found: list[Path] = []
    for entry in _directory_entries(base.parent, cache):
        name = entry.name
        if not name.startswith(stem + "."):
            continue
        format_id, dot, extension = name[len(stem) + 1:].rpartition(".")
        if (dot and extension.lower() in MEDIA_EXTENSIONS
                and COMPLETED_FORMAT.fullmatch(format_id)
                and entry.is_file()):
            found.append(entry)
    return found


def partial_artifacts(path: str, engine: str, *,
                      cache: dict[Path, list[Path]] | None = None) -> list[Path]:
    """Unfinished temp/resume files owned by a destination (never final data)."""
    if not path:
        return []
    base = Path(path)
    found: list[Path] = []
    seen: set[str] = set()

    def add(entry: Path) -> None:
        key = str(entry)
        if key not in seen:
            seen.add(key)
            found.append(entry)

    for suffix in DIRECT_PARTIAL_SUFFIXES:
        add(Path(path + suffix))
    fragment = re.compile(re.escape(base.name) + r"\.part-Frag\d+")
    for entry in _directory_entries(base.parent, cache):
        if fragment.fullmatch(entry.name):
            add(entry)
    if engine == "ytdlp":
        for entry in _ytdlp_sibling_partials(base, cache):
            add(entry)
    return found


def partial_sidecar_targets(old_path: str, new_path: str,
                            engine: str) -> list[tuple[Path, Path]]:
    """Existing partial files of *old_path* mapped beside *new_path*."""
    if not old_path or not new_path:
        return []
    old = Path(old_path)
    new = Path(new_path)
    pairs: list[tuple[Path, Path]] = []
    for artifact in download_artifacts(old_path, engine):
        try:
            if not (artifact.is_file() or artifact.is_dir()):
                continue
        except OSError:
            continue
        name = artifact.name
        if old.name and name.startswith(old.name + "."):
            target = new.with_name(new.name + name[len(old.name):])
        elif old.stem and name.startswith(old.stem + "."):
            target = new.with_name(new.stem + name[len(old.stem):])
        else:
            continue
        pairs.append((artifact, target))
    return pairs


def download_artifacts(path: str, engine: str, *,
                       cache: dict[Path, list[Path]] | None = None) -> list[Path]:
    """Partial/state/completed-format files owned by a destination."""
    if not path:
        return []
    entries = cache if cache is not None else {}
    artifacts = list(partial_artifacts(path, engine, cache=entries))
    if engine == "ytdlp":
        artifacts.extend(completed_streams(Path(path), cache=entries))
    return artifacts
