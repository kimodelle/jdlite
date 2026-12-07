"""Shared job types for the two download engines."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


class JobError(Exception):
    """A download failed with a message that is safe to show to the user."""


class JobStopped(JobError):
    """The job was asked to stop (pause keeps partial data, stop keeps it too)."""

    def __init__(self, paused: bool) -> None:
        super().__init__("paused" if paused else "stopped")
        self.paused = paused


class JobCancelled(JobError):
    """The job was cancelled and its partial files should be removed."""


class JobChallenge(JobError):
    """The server asked for a captcha or browser verification.

    This is not a retryable failure: the manager parks the link in the captcha
    hand-off queue instead of counting an attempt or opening a new job.
    """

    def __init__(self, reason: str, provider: str = "", status: int = 0,
                 url: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.provider = provider
        self.status = int(status or 0)
        #: Final URL after redirects, which is the page the browser must open.
        self.url = url


@dataclass
class Result:
    path: str
    size: int
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class JobOptions:
    """Everything a job needs that is not part of the link itself."""

    dest: Path
    chunks: int = 4
    retries: int = 3
    timeout: int = 40
    proxy: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    user_agent: str = ""
    speed_limit: int = 0
    ytdlp_path: str = ""
    cookies_browser: str = ""
    #: Scoped cookies exported from the page crawl. Kept in memory; yt-dlp is
    #: handed a temporary Netscape file so its own domain/path rules apply.
    cookie_entries: list[dict[str, Any]] = field(default_factory=list)
    username: str = ""
    password: str = ""
    format_selector: str = ""
    #: Container the yt-dlp job must end up in; empty means the default
    #: (one MP4 for video), ``auto`` keeps whatever the source merges into.
    container: str = ""
    #: Paths already promised to other queued links (yt-dlp output naming).
    reserved_paths: set[str] = field(default_factory=set)


class JobBase:
    """Common control surface used by :class:`DownloadManager`."""

    def __init__(self) -> None:
        import threading

        self.stop = threading.Event()
        self.cancelled = threading.Event()
        self.pause_intent = False
        self.dest: Path | None = None
        #: Set by an engine as soon as it has a verified result, before the
        #: manager receives the done event, so a completion-boundary pause can
        #: settle as Finished.
        self.completed: Result | None = None
        #: True while valid bytes are being renamed/published. A pause must not
        #: stop this phase or demote the link; it finishes and settles Finished.
        self.finalising = False

    def request_stop(self, pause: bool = False) -> None:
        self.pause_intent = pause
        self.stop.set()

    def request_cancel(self) -> None:
        self.pause_intent = False
        self.cancelled.set()
        self.stop.set()

    def run(self) -> Result:  # pragma: no cover - interface
        raise NotImplementedError
