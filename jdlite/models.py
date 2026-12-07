"""Data model: packages, links and their states."""
from __future__ import annotations

import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Iterable


def new_uid() -> str:
    return uuid.uuid4().hex[:16]


#: ``Link.error`` prefix for a finished download whose archive did not extract.
EXTRACTION_FAILED = "extraction failed"


class State:
    """String constants for link states (stored in JSON, so keep them stable)."""

    QUEUED = "queued"
    ACTIVE = "active"
    PAUSED = "paused"
    #: The server asked for a captcha; the link waits for the browser hand-off.
    CHALLENGE = "challenge"
    FINISHED = "finished"
    FAILED = "failed"
    OFFLINE = "offline"
    SKIPPED = "skipped"
    UNVERIFIED = "unverified"
    EXTRACTING = "extracting"

    LABELS = {
        QUEUED: "Queued",
        ACTIVE: "Downloading",
        PAUSED: "Paused",
        CHALLENGE: "Captcha required",
        FINISHED: "Finished",
        FAILED: "Error",
        OFFLINE: "Offline",
        SKIPPED: "Already exists",
        UNVERIFIED: "File exists (unverified)",
        EXTRACTING: "Extracting",
    }

    #: states that mean "still part of the download queue".  A challenged
    #: link is pending: it is neither running nor finished, so a queue with a
    #: captcha waiting must not claim that all downloads are complete.
    PENDING = (QUEUED, ACTIVE, PAUSED, CHALLENGE, EXTRACTING)

    @classmethod
    def label(cls, value: str) -> str:
        return cls.LABELS.get(value, value.capitalize() or "Unknown")


@dataclass
class Link:
    url: str
    name: str = ""
    size: int | None = None
    downloaded: int = 0
    state: str = State.QUEUED
    host: str = ""
    error: str = ""
    comment: str = ""
    path: str = ""
    engine: str = "http"
    priority: int = 0
    added: float = field(default_factory=time.time)
    finished: float | None = None
    uid: str = field(default_factory=new_uid)
    meta: dict[str, Any] = field(default_factory=dict)

    # runtime only (not persisted)
    speed: float = 0.0
    connections: int = 0

    # ------------------------------------------------------------------ helpers
    @property
    def progress(self) -> float | None:
        if self.state == State.UNVERIFIED:
            # A same-size destination is not verified output: its bytes are
            # not this download's progress, so it must never read as 100%.
            return None
        if self.size and self.size > 0:
            return max(0.0, min(1.0, self.downloaded / self.size))
        if self.state == State.FINISHED:
            return 1.0
        return None

    @property
    def eta(self) -> float | None:
        if not self.speed or self.speed <= 0 or not self.size:
            return None
        remaining = self.size - self.downloaded
        if remaining <= 0:
            return 0.0
        return remaining / self.speed

    @property
    def remaining(self) -> int | None:
        if self.size is None:
            return None
        return max(0, self.size - self.downloaded)

    @property
    def display_name(self) -> str:
        return self.name or self.url.rsplit("/", 1)[-1] or self.url

    def is_pending(self) -> bool:
        return self.state in State.PENDING

    def is_active(self) -> bool:
        return self.state == State.ACTIVE

    @property
    def extraction_failed(self) -> bool:
        """The download finished but its archive could not be extracted."""
        return (self.state == State.FINISHED
                and self.error.startswith(EXTRACTION_FAILED))

    @property
    def extraction_error(self) -> str:
        """The extraction failure reason, without the ``extraction failed`` prefix."""
        if not self.extraction_failed:
            return ""
        return self.error[len(EXTRACTION_FAILED):].lstrip(": ").strip()

    # --------------------------------------------------------------- serialize
    def to_dict(self) -> dict[str, Any]:
        return {
            "uid": self.uid,
            "url": self.url,
            "name": self.name,
            "size": self.size,
            "downloaded": self.downloaded,
            "state": self.state,
            "host": self.host,
            "error": self.error,
            "comment": self.comment,
            "path": self.path,
            "engine": self.engine,
            "priority": self.priority,
            "added": self.added,
            "finished": self.finished,
            "meta": self.meta,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Link":
        known = {
            "uid", "url", "name", "size", "downloaded", "state", "host", "error",
            "comment", "path", "engine", "priority", "added", "finished", "meta",
        }
        return cls(**{key: value for key, value in data.items() if key in known})


#: Suffixes a quality pick may replace on a link's visible name.
_QUALITY_SUFFIXES = {".mp4", ".mkv", ".webm", ".m4a", ".opus", ".ogg", ".mp3"}


def apply_quality(link: "Link", choice: dict[str, Any] | None) -> bool:
    """Store (or clear) a yt-dlp quality pick on *link*.

    Returns True when the link changed.  The caller owns signalling and
    persistence, so the LinkGrabber and the download queue share one rule for
    what a pick does to the visible name, the size and ``meta``.
    """
    if not choice:
        stored = link.meta.pop("quality", None)
        if not isinstance(stored, dict):
            return False
        # Undo the suffix that the container pick imposed, unless the user
        # has renamed the link in the meantime.
        previous = str(stored.get("was") or "")
        if previous and previous != link.name:
            link.name = previous
        return True
    picked = dict(choice)
    stored = link.meta.get("quality")
    if isinstance(stored, dict) and stored.get("was"):
        picked.setdefault("was", stored["was"])
    else:
        picked["was"] = link.name
    link.meta["quality"] = picked
    # The visible name must announce the file the job will actually produce,
    # including when a container is forced.
    extension = str(picked.get("ext") or picked.get("container") or "")
    extension = extension.lstrip(".").lower()
    if extension:
        stem, suffix = os.path.splitext(link.name)
        if stem and suffix.lower() in _QUALITY_SUFFIXES:
            link.name = f"{stem}.{extension}"
    size = picked.get("size")
    if isinstance(size, int) and size > 0:
        link.size = size
    return True


@dataclass
class Package:
    name: str
    comment: str = ""
    folder: str = ""
    added: float = field(default_factory=time.time)
    uid: str = field(default_factory=new_uid)
    links: list[Link] = field(default_factory=list)
    enabled: bool = True

    # ------------------------------------------------------------------ helpers
    @property
    def total_size(self) -> int | None:
        sizes = [link.size for link in self.links if link.size is not None]
        if not sizes:
            return None
        return sum(sizes)

    @property
    def progress(self) -> float | None:
        # Stale same-size destinations are not progress: exclude them so they
        # can neither inflate the aggregate nor blank out real downloads.
        measured = [link for link in self.links if link.state != State.UNVERIFIED]
        if any(link.size is None and link.state in State.PENDING
               for link in measured):
            # A running transfer of unknown length makes the total unknowable;
            # never let the known bytes read as complete.
            return None
        sized = [link for link in measured if link.size is not None]
        total = sum(link.size for link in sized)
        if total:
            done = sum(link.downloaded for link in sized)
            progress = max(0.0, min(1.0, done / total))
            if progress >= 1.0 and any(link.state == State.UNVERIFIED
                                       for link in self.links):
                # An unverified member means the package is not complete.
                return None
            return progress
        if measured and all(link.state in (State.FINISHED, State.SKIPPED)
                            for link in measured):
            return 1.0
        return None

    def pending_links(self) -> list[Link]:
        return [link for link in self.links if link.is_pending()]

    def iter_states(self) -> Iterable[str]:
        for link in self.links:
            yield link.state

    def to_dict(self) -> dict[str, Any]:
        return {
            "uid": self.uid,
            "name": self.name,
            "comment": self.comment,
            "folder": self.folder,
            "added": self.added,
            "enabled": self.enabled,
            "links": [link.to_dict() for link in self.links],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Package":
        links = [Link.from_dict(item) for item in data.get("links", []) if isinstance(item, dict)]
        return cls(
            name=str(data.get("name") or "Package"),
            comment=str(data.get("comment") or ""),
            folder=str(data.get("folder") or ""),
            added=float(data.get("added") or time.time()),
            uid=str(data.get("uid") or new_uid()),
            enabled=bool(data.get("enabled", True)),
            links=links,
        )
