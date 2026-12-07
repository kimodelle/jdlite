"""yt-dlp destination artifact naming.

A merged yt-dlp download may leave completed per-format files beside the
reserved output name.  Rename refusal and delete-with-files must use exactly
the same predicate, so both go through :func:`download_artifacts`.
"""
from __future__ import annotations

import glob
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


def completed_streams(base: Path) -> list[Path]:
    """Return completed yt-dlp format files belonging to *base*."""
    stem = base.stem if base.suffix else base.name
    try:
        entries = base.parent.iterdir()
    except OSError:
        return []
    found: list[Path] = []
    for entry in entries:
        name = entry.name
        if not name.startswith(stem + "."):
            continue
        format_id, dot, extension = name[len(stem) + 1:].rpartition(".")
        if (dot and extension.lower() in MEDIA_EXTENSIONS
                and COMPLETED_FORMAT.fullmatch(format_id)
                and entry.is_file()):
            found.append(entry)
    return found


def download_artifacts(path: str, engine: str) -> list[Path]:
    """Partial/state/completed-format files owned by a destination."""
    if not path:
        return []
    base = Path(path)
    sidecars = [Path(path + ".part"), Path(path + ".part.json"),
                Path(path + ".ytdl")]
    if engine == "ytdlp":
        # yt-dlp names fragments after the stem, e.g. video.mp4.part,
        # video.f137.mp4.part or (extensionless) video.mp4.part.
        prefixes = {base.name, base.stem}
        for prefix in prefixes:
            for tail in (".*.part", ".*.ytdl"):
                sidecars.extend(base.parent.glob(glob.escape(prefix) + tail))
        sidecars.extend(completed_streams(base))
    return sidecars
