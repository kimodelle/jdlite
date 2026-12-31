"""The download queue: scheduling, job lifecycle, retries and persistence."""
from __future__ import annotations

import logging
import os
import queue
import re
import shutil
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from PyQt6.QtCore import QObject, QTimer, pyqtSignal

from .accounts import AccountStore, auth_headers_for
from .agent_log import AgentLog
from .archive import (extract_archive, is_archive, is_first_volume, set_name,
                     volume_key)
from .captcha import merge_entries, parse_challenge_input
from .config import ACCOUNTS_FILE, DOWNLOADS_FILE, Settings, config_dir
from .destinations import (effective_folder as effective_destination,
                           resolve_folder)
from .engine_http import HttpJob
from .engine_ytdlp import YtdlpJob
from .engines import (JobBase, JobCancelled, JobChallenge, JobError, JobOptions,
                      JobPassword, JobPasswordRejected, JobStopped, Result)
from .hosters import hoster_for, hoster_named
from .models import EXTRACTION_FAILED, Link, Package, State, apply_quality
from .net import (CookieStore, RateLimiter, sanitize_filename, ts_source_output_name,
                  unique_media_path, unique_path)
from .packagizer import prepare_package
from .plugins import host_label
from .stats import StatsTracker
from .store import read_json, write_json
from .ytdlp_artifacts import (DIRECT_PARTIAL_SUFFIXES, download_artifacts,
                              partial_sidecar_targets)

log = logging.getLogger(__name__)

FILE_RETRIES = 2  # retries of a whole link, on top of per-connection retries
_MAX_REMEMBERED_ROOTS = 32
#: Link meta flag for a link stopped by hand and held in Queued until Start.
_MANUAL_STOP_META = "manual_stop"
_ORPHAN_TEMP_FRAGMENT = re.compile(r"\.part-Frag\d+$")
_PERMANENT_ERROR_MARKERS = ("HTTP 404", "HTTP 410", "HTTP 403", "HTTP 401",
                           "not available")
_FATAL_ERROR_MARKERS = ("yt-dlp: ERROR: Unsupported URL", "not installed")


class _JobTagged(tuple):
    """Tuple value carrying the job token that produced it."""

    def __new__(cls, fields: tuple, job_token: int):
        value = super().__new__(cls, fields)
        value.job_token = job_token
        return value


def _is_orphan_temp_name(name: str) -> bool:
    """True for a known unfinished temp artifact name (never a final payload)."""
    return name.endswith(DIRECT_PARTIAL_SUFFIXES) or bool(
        _ORPHAN_TEMP_FRAGMENT.search(name))


def _remove_temp_path(path: Path) -> None:
    """Delete one temp artifact; yt-dlp sometimes leaves a .temp folder."""
    try:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)
    except OSError:
        pass


def _path_keys(path: str | Path) -> set[str]:
    raw = Path(path).expanduser()
    keys = {str(raw)}
    try:
        keys.add(str(raw.resolve(strict=False)))
    except (OSError, RuntimeError, ValueError):
        pass
    return keys


def _is_within(root: Path, candidate: Path) -> bool:
    try:
        candidate.relative_to(root)
        return True
    except ValueError:
        return False


def _folder_id(path: Path) -> tuple[int, int] | None:
    """Device and inode of the folder that holds *path*, or None if unreadable.

    An unmounted drive leaves its mount-point folder behind, but that folder
    then points at the underlying filesystem with another device or inode.
    This lets finished-path pruning tell an absent drive from a deleted file.
    """
    try:
        info = os.stat(path.parent)
    except (OSError, RuntimeError, ValueError):
        return None
    return (info.st_dev, info.st_ino)


def _parse_folder_id(value: object) -> tuple[int, int] | None:
    """Read a saved ``[device, inode]`` pair, or return None when invalid."""
    if (isinstance(value, (list, tuple)) and len(value) == 2
            and all(isinstance(part, int) and not isinstance(part, bool)
                    and part >= 0 for part in value)):
        return (value[0], value[1])
    return None


def _directory_is_temp_only(path: Path) -> bool:
    """True when a candidate .temp folder holds only known temp artifacts."""
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                if entry.is_symlink():
                    return False
                if entry.is_dir(follow_symlinks=False):
                    if not _is_orphan_temp_name(entry.name):
                        return False
                    if not _directory_is_temp_only(Path(entry.path)):
                        return False
                elif not _is_orphan_temp_name(entry.name):
                    return False
    except OSError:
        return False
    return True


def _normalise_sweep_roots(roots: list[Path]) -> list[Path]:
    resolved_roots: list[Path] = []
    for raw in roots:
        try:
            candidate = Path(raw).expanduser()
            lexical = Path(os.path.abspath(candidate))
            if not lexical.is_dir():
                continue
            root = lexical.resolve(strict=True)
            if root != lexical:
                # Never follow a symlink at or above a sweep root.
                continue
        except (OSError, RuntimeError, ValueError):
            continue
        if any(root == other or _is_within(other, root)
               for other in resolved_roots):
            continue
        resolved_roots = [other for other in resolved_roots
                          if not _is_within(root, other)]
        resolved_roots.append(root)
    return resolved_roots


def _protected_keys(protected_paths: set[str] | list[str]) -> set[str]:
    protected: set[str] = set()
    for raw in protected_paths:
        if raw:
            protected.update(_path_keys(raw))
    return protected


def _has_protected_below(directory: Path, protected: set[str]) -> bool:
    keys = _path_keys(directory)
    for value in protected:
        protected_path = Path(value)
        if value in keys or protected_path == directory or _is_within(
                directory, protected_path):
            return True
    return False


@dataclass
class OrphanSweepPlan:
    """Temp artifacts found by a read-only walk of the download roots."""

    candidates: list[Path] = field(default_factory=list)
    remaining: list[str] = field(default_factory=list)


def plan_orphan_temp_sweep(roots: list[Path],
                           protected_paths: set[str] | list[str]
                           ) -> OrphanSweepPlan:
    """Walk *roots* and plan which temp artifacts can be deleted.

    Only known unfinished artifact names are candidates. Symlinks are never
    followed or planned for deletion, protected paths are never planned, and
    non-temp files inside a ``.temp`` folder stop the folder from being
    removed as a whole. This function deletes nothing, so it can run off the
    UI thread.
    """
    resolved_roots = _normalise_sweep_roots(roots)
    protected = _protected_keys(protected_paths)
    plan = OrphanSweepPlan()
    seen_remaining: set[str] = set()

    def report(path: Path) -> None:
        key = str(path)
        if key not in seen_remaining:
            seen_remaining.add(key)
            plan.remaining.append(key)

    def is_protected(path: Path) -> bool:
        return bool(_path_keys(path) & protected)

    for root in resolved_roots:
        errors: list[OSError] = []
        for dirpath, dirnames, filenames in os.walk(
                root, topdown=True, followlinks=False, onerror=errors.append):
            base = Path(dirpath)
            kept_dirs: list[str] = []
            for name in dirnames:
                entry = base / name
                if entry.is_symlink():
                    if _is_orphan_temp_name(name):
                        report(entry)
                    continue
                if not _is_orphan_temp_name(name):
                    kept_dirs.append(name)
                    continue
                if not _is_within(root, entry):
                    continue
                if is_protected(entry):
                    # Owned temp directory: keep the whole subtree intact.
                    continue
                if _has_protected_below(entry, protected):
                    # A normal folder whose name ends with a temp suffix:
                    # descend and sweep only unowned temp artifacts inside.
                    kept_dirs.append(name)
                    continue
                if _directory_is_temp_only(entry):
                    plan.candidates.append(entry)
                    continue
                kept_dirs.append(name)
            dirnames[:] = kept_dirs
            for name in filenames:
                if not _is_orphan_temp_name(name):
                    continue
                entry = base / name
                if not _is_within(root, entry):
                    continue
                if entry.is_symlink():
                    report(entry)
                    continue
                try:
                    resolved = entry.resolve(strict=False)
                except (OSError, RuntimeError, ValueError):
                    report(entry)
                    continue
                if not _is_within(root, resolved):
                    continue
                if is_protected(entry):
                    continue
                plan.candidates.append(entry)
        for error in errors:
            filename = getattr(error, "filename", None)
            if filename:
                report(Path(filename))
    return plan


def apply_orphan_temp_sweep(roots: list[Path],
                            protected_paths: set[str] | list[str],
                            plan: OrphanSweepPlan) -> tuple[int, list[str]]:
    """Delete planned candidates after re-checking them against fresh state.

    Call this on the thread that owns the download queue. Each candidate is
    checked again for symlinks, root boundaries, protection and folder
    contents, because the plan may come from a worker thread while new links
    were added.
    """
    resolved_roots = _normalise_sweep_roots(roots)
    protected = _protected_keys(protected_paths)
    removed = 0
    remaining = list(plan.remaining)
    seen_remaining = set(remaining)

    def report(path: Path) -> None:
        key = str(path)
        if key not in seen_remaining:
            seen_remaining.add(key)
            remaining.append(key)

    for raw in plan.candidates:
        try:
            lexical = Path(os.path.abspath(raw))
        except (OSError, RuntimeError, ValueError):
            continue
        root = next((item for item in resolved_roots
                     if lexical != item and _is_within(item, lexical)), None)
        if root is None or not _is_orphan_temp_name(lexical.name):
            continue
        try:
            if lexical.is_symlink():
                report(lexical)
                continue
            if not lexical.exists():
                continue
            if lexical.resolve(strict=False) != lexical:
                # A parent folder was replaced by a symlink after planning.
                continue
            if bool(_path_keys(lexical) & protected):
                continue
            if lexical.is_dir():
                if _has_protected_below(lexical, protected):
                    continue
                if not _directory_is_temp_only(lexical):
                    continue
            elif not lexical.is_file():
                continue
        except (OSError, RuntimeError, ValueError):
            continue
        _remove_temp_path(lexical)
        if lexical.exists() or lexical.is_symlink():
            report(lexical)
        else:
            removed += 1
    return removed, remaining


def sweep_orphan_temp_sidecars(roots: list[Path],
                               protected_paths: set[str] | list[str]
                               ) -> tuple[int, list[str]]:
    """Delete orphaned temp sidecars strictly inside *roots*.

    Only known unfinished artifact names are candidates. Symlinks are never
    followed or deleted, protected paths are never touched, and non-temp files
    inside a ``.temp`` folder stop the folder from being removed as a whole.
    Returns ``(removed_count, remaining_paths)``.
    """
    plan = plan_orphan_temp_sweep(roots, protected_paths)
    return apply_orphan_temp_sweep(roots, protected_paths, plan)


@dataclass
class CleanupReport:
    """Result of the Clean errors action."""

    failed_links: int = 0
    orphan_files: int = 0
    remaining: list[str] = field(default_factory=list)


@dataclass
class CleanupRequest:
    """Snapshot taken before the orphan sweep is planned off the UI thread."""

    failed_links: int
    roots: list[Path]
    protected: set[str]



@dataclass
class CaptchaEntry:
    """One link parked in the captcha/password hand-off queue."""

    uid: str
    name: str
    url: str
    reason: str
    provider: str
    detected: float
    #: The browser was handed this challenge (at least once).
    opened: bool = False
    #: ``captcha`` opens the browser; ``password`` asks for the file password
    #: in the same hand-off dock.
    kind: str = "captcha"



class DownloadManager(QObject):
    linkUpdated = pyqtSignal(str)
    packageUpdated = pyqtSignal(str)
    structureChanged = pyqtSignal()
    statsChanged = pyqtSignal(dict)
    logMessage = pyqtSignal(str, str)
    notification = pyqtSignal(str, str)
    #: A link just joined the captcha queue; the window reveals its panel.
    challengeAdded = pyqtSignal(str)
    #: Queue contents or their opened state changed.
    challengesChanged = pyqtSignal()
    #: A challenge was handed to the browser; the window selects that row.
    challengeOpened = pyqtSignal(str)

    def __init__(self, settings: Settings, accounts: AccountStore,
                 stats: StatsTracker, parent: QObject | None = None,
                 agent_log: AgentLog | None = None) -> None:
        super().__init__(parent)
        self.settings = settings
        self.accounts = accounts
        self.stats = stats
        self.agent_log = agent_log

        self.packages: list[Package] = []
        self._index: dict[str, tuple[Package, Link]] = {}
        self._jobs: dict[str, JobBase] = {}
        self._threads: dict[str, threading.Thread] = {}
        self._events: queue.Queue = queue.Queue()
        self._results: dict[str, tuple[str, int, dict]] = {}
        self._settled: set[str] = set()
        #: Job identity tags events and results so a restarted link ignores
        #: anything still arriving from the old job attempt.
        self._job_seq = 0
        self._job_tokens: dict[str, int] = {}
        self._event_tokens: dict[str, int] = {}
        #: Links the user stopped by hand. They stay Queued without an error,
        #: but the scheduler must not start them again until a deliberate Start.
        self._stopped: set[str] = set()
        #: Links told to Start while a stopped finalising job was still active.
        self._restart_after_job: set[str] = set()
        self._running = True
        self._taken_paths: set[str] = set()
        #: Completed payload paths that must never be cleaned as temp files,
        #: including after their row is removed or the app restarts.
        self._final_payloads: set[str] = set()
        #: Device and inode of each finished payload's folder when it was last
        #: seen. A different folder id means the drive may be unmounted.
        self._final_payload_folders: dict[str, tuple[int, int]] = {}
        #: Payloads whose Remove and delete files could not run yet (for
        #: example on an unmounted drive). The folder id in
        #: _final_payload_folders decides when the same folder returns; a
        #: pending path without a folder id is dropped and stays protected.
        self._pending_deletions: set[str] = set()
        #: Current and previous download roots. Persisted so Clean errors can
        #: still sweep temp files in a folder JDLite no longer downloads to.
        self._remembered_roots: list[str] = []
        # Cookies learned while scraping are session data, not queue state:
        # keep them in memory so downloads.json never stores a login cookie.
        self._link_cookies: dict[str, list[dict]] = {}
        #: File passwords entered through the hand-off queue.  Memory only:
        #: downloads.json must never contain a password.
        self._link_passwords: dict[str, str] = {}
        #: Solved captcha widget tokens from the hand-off queue. Memory only:
        #: downloads.json must never contain a token.
        self._link_captcha_tokens: dict[str, str] = {}
        #: Captcha/password hand-off queue, oldest detection first when queried.
        self._challenges: dict[str, CaptchaEntry] = {}
        #: Installed by the window; absence keeps headless runs from opening a
        #: real browser.  Only the queue head is opened automatically.
        self.browser_opener = None
        self._error_streak = 0
        self._batch = 0
        self._dirty = False
        self._last_save = time.time()
        self._last_stats = 0.0
        self.limiter = RateLimiter(settings.speed_limit_bytes)
        self.cookies = CookieStore()
        self._archive_pool: list[threading.Thread] = []
        self._pending_extraction: list[str] = []
        #: Failures already announced by their own notification; a later queue
        #: completion must neither repeat them nor claim a clean finish.
        self._notified_failures: set[str] = set()
        self._closing = False
        self._destination_scope_at = self._destination_scope()
        #: Links skipped by a folder change while their job was still active.
        self._deferred_retarget: set[str] = set()
        #: Scope that the deferred links still use, kept in saves until settled.
        self._deferred_scope: tuple[str, bool] | None = None
        #: Active links waiting for their job to stop before moving to a new
        #: folder: uid -> (target folder, resume the download after the move).
        self._pending_moves: dict[str, tuple[Path, bool]] = {}

        self._timer = QTimer(self)
        self._timer.setInterval(250)
        self._timer.timeout.connect(self.tick)
        self._timer.start()

        self.load()
        if self.settings.auto_retry_failed:
            self.apply_auto_retry()
        else:
            self.cancel_auto_retries()

    # ------------------------------------------------------------------ setup
    def _store_path(self) -> Path:
        return config_dir() / DOWNLOADS_FILE

    def load(self) -> None:
        data = read_json(self._store_path(), {})
        packages: list[Package] = []
        if isinstance(data, dict):
            raw_finished = data.get("finished_paths")
            if isinstance(raw_finished, list):
                self._final_payloads.update(
                    str(path) for path in raw_finished
                    if isinstance(path, str) and path)
            raw_pending = data.get("pending_deletions")
            pending_paths: set[str] = set()
            if isinstance(raw_pending, list):
                for raw_path in raw_pending:
                    if isinstance(raw_path, str) and raw_path:
                        pending_paths.add(raw_path)
                        self._final_payloads.add(raw_path)
            elif isinstance(raw_pending, dict):
                # Interim saves stored a path -> folder id table. Keep those
                # paths protected, but never load them as pending deletes.
                for raw_path in raw_pending:
                    if isinstance(raw_path, str) and raw_path:
                        self._final_payloads.add(raw_path)
            raw_folders = data.get("finished_folders")
            if isinstance(raw_folders, dict):
                for raw_path, folder in raw_folders.items():
                    parsed = _parse_folder_id(folder)
                    if (isinstance(raw_path, str)
                            and raw_path in self._final_payloads
                            and parsed is not None):
                        self._final_payload_folders[raw_path] = parsed
            # A pending delete needs its saved folder id. Without one it is
            # cancelled at parse time and the path stays protected.
            self._pending_deletions.update(
                path for path in pending_paths
                if path in self._final_payload_folders)
            raw_roots = data.get("download_roots")
            if isinstance(raw_roots, list):
                for raw in raw_roots:
                    if not isinstance(raw, str) or not raw.strip():
                        continue
                    try:
                        candidate = Path(raw).expanduser()
                    except (OSError, RuntimeError, ValueError):
                        continue
                    if candidate.is_absolute():
                        self._remember_saved_root(candidate)
        raw_packages = data.get("packages", []) if isinstance(data, dict) else []
        for raw in raw_packages:
            if not isinstance(raw, dict):
                continue
            try:
                package = Package.from_dict(raw)
            except (TypeError, ValueError):
                continue
            for link in package.links:
                if not link.host:
                    link.host = host_label(link.url)
                if link.state == State.EXTRACTING:
                    # The archive is on disk; extraction resumes below instead
                    # of treating the finished download as a fresh one.
                    link.state = State.FINISHED
                elif link.state == State.ACTIVE:
                    link.state = State.QUEUED
                elif link.state == State.SKIPPED and link.engine != "file":
                    # Older builds called a same-size destination "Already
                    # exists" without reading it; make that explicit now.
                    link.state = State.UNVERIFIED
                if link.state == State.FINISHED and link.path and not Path(link.path).exists():
                    # Do not silently download it again: flag it so Start is an
                    # explicit decision (and never re-fetch a deleted payload).
                    link.state = State.OFFLINE
                    link.error = "file is missing"
                if link.state == State.QUEUED and link.meta.get(_MANUAL_STOP_META):
                    # A manual Stop survives a restart until a deliberate Start.
                    self._stopped.add(link.uid)
                elif link.meta.pop(_MANUAL_STOP_META, None) is not None:
                    self._dirty = True
                if (link.path and link.state in (State.FINISHED, State.UNVERIFIED,
                                                 State.SKIPPED)
                        and Path(link.path).exists()):
                    self._remember_final_payload(link.path)
                if link.state == State.CHALLENGE:
                    meta = link.meta.get("challenge")
                    if not isinstance(meta, dict):
                        meta = {}
                    try:
                        detected = float(meta.get("detected") or link.added)
                    except (TypeError, ValueError):
                        detected = link.added
                    self._challenges[link.uid] = CaptchaEntry(
                        uid=link.uid,
                        name=link.display_name,
                        # The browser must open the page that actually showed
                        # the challenge, not a redirecting short link.
                        url=str(meta.get("url") or link.url),
                        reason=str(meta.get("reason") or link.error
                                   or "Captcha required"),
                        provider=str(meta.get("provider") or ""),
                        detected=detected,
                        kind=str(meta.get("kind") or "captcha"),
                    )
                if (self.settings.auto_extract and link.state == State.FINISHED
                        and link.path and Path(link.path).exists()
                        and is_archive(Path(link.path))
                        and is_first_volume(Path(self._volume_name(link)))):
                    target = self._extraction_target(link)
                    if (link.meta.get("extracted") is None
                            and (not self.settings.extract_subfolder
                                 or not target.exists())):
                        self._pending_extraction.append(link.uid)
                self._index[link.uid] = (package, link)
                if link.path:
                    self._taken_paths.add(link.path)
            packages.append(package)
        self.packages = packages
        pending = sum(1 for _pkg, link in self._index.values() if link.is_pending())
        if packages:
            log.info("restored %s package(s), %s pending link(s)", len(packages), pending)
        saved_scope = None
        if isinstance(data, dict) and "download_dir" in data:
            saved_scope = (str(data.get("download_dir") or ""),
                           bool(data.get("folder_per_package", True)))
        if saved_scope is not None and saved_scope[0]:
            self._remember_saved_root(saved_scope[0])
        if saved_scope is not None and saved_scope != self._destination_scope():
            # The download folder changed while the application was closed;
            # pending links follow it (and move their partial files) on load.
            self._destination_scope_at = saved_scope
            self.sync_download_dir()
        else:
            self._destination_scope_at = self._destination_scope()
        self._remember_current_roots()
        # Run saved deletes before capturing folder ids: a pending entry
        # without a folder id must not gain the current folder id and delete.
        self._process_pending_deletions()
        # Older saves have no device ids. Capture them for payloads that are
        # present now so a later unmount cannot make them look deleted.
        for raw in list(self._final_payloads):
            if raw not in self._final_payload_folders:
                self._remember_final_payload(raw)

    def save(self) -> None:
        self._remember_current_roots()
        persisted_scope = self._deferred_scope or self._destination_scope_at
        payload = {"version": 1, "saved": time.time(),
                   "download_dir": persisted_scope[0],
                   "folder_per_package": persisted_scope[1],
                   "finished_paths": sorted(self._final_payloads),
                   "finished_folders": {
                       path: list(folder) for path, folder in
                       sorted(self._final_payload_folders.items())
                       if path in self._final_payloads},
                   "pending_deletions": sorted(self._pending_deletions),
                   "download_roots": list(self._remembered_roots),
                   "packages": [package.to_dict() for package in self.packages]}
        write_json(self._store_path(), payload)
        self._last_save = time.time()
        self._dirty = False

    # ------------------------------------------------------------------ lookup
    def lookup(self, uid: str) -> tuple[Package, Link] | None:
        return self._index.get(uid)

    def iter_links(self):
        for package in self.packages:
            for link in package.links:
                yield package, link

    def find_package(self, uid: str | None) -> Package | None:
        if not uid:
            return None
        for package in self.packages:
            if package.uid == uid:
                return package
        return None

    def pending_count(self) -> int:
        return sum(1 for _pkg, link in self._index.values() if link.is_pending())

    def _extraction_failures(self) -> list[Link]:
        """Finished downloads whose archive could not be extracted."""
        return [link for _package, link in self._index.values()
                if link.extraction_failed]

    def is_running(self) -> bool:
        return self._running

    def urls_in_queue(self) -> set[str]:
        return {link.url for _pkg, link in self._index.values() if link.is_pending()}

    # ------------------------------------------------------------------ captcha
    def _ordered_challenges(self) -> list[CaptchaEntry]:
        return sorted(self._challenges.values(),
                      key=lambda entry: (entry.detected, entry.name))

    def captcha_queue(self) -> list[CaptchaEntry]:
        """The hand-off queue, oldest entry first."""
        return self._ordered_challenges()

    def _enter_challenge(self, package: Package, link: Link, reason: str,
                         provider: str = "", status: int = 0,
                         url: str = "") -> None:
        """Park a challenged link and hand the queue head to the browser."""
        self._enter_handoff(package, link, reason, provider, status, url,
                            kind="captcha", auto_open=True)

    def _enter_password(self, package: Package, link: Link, reason: str,
                        url: str = "") -> None:
        """Park a password-protected link in the same hand-off queue."""
        self._enter_handoff(package, link, reason, "Password", 0, url,
                            kind="password", auto_open=False)

    def _enter_handoff(self, package: Package, link: Link, reason: str,
                       provider: str = "", status: int = 0, url: str = "",
                       *, kind: str = "captcha", auto_open: bool = True) -> None:
        """Park a link that needs the user, for a captcha or a password."""
        if link.state == State.CHALLENGE:
            return
        now = time.time()
        first = not self._challenges
        target_url = url or link.url
        link.state = State.CHALLENGE
        link.error = reason
        link.speed = 0.0
        link.connections = 0
        # A new challenge makes any earlier widget token stale.
        self._link_captcha_tokens.pop(link.uid, None)
        link.meta["challenge"] = {
            "reason": reason,
            "provider": provider,
            "status": int(status or 0),
            "detected": now,
            "url": target_url,
            "kind": kind,
        }
        self._challenges[link.uid] = CaptchaEntry(
            uid=link.uid,
            name=link.display_name,
            url=target_url,
            reason=reason,
            provider=provider,
            detected=now,
            kind=kind,
        )
        self._dirty = True
        # Persist the queue before handing off: a crash must not lose the
        # challenge, and a restart shows it again instead of retrying a 403.
        self.save()
        if self._closing:
            # Shutdown may drain a challenge that arrived at the same instant;
            # never pop a browser or touch closing widgets for it.
            return
        self.linkUpdated.emit(link.uid)
        self.packageUpdated.emit(package.uid)
        if kind == "password":
            self.logMessage.emit(
                "warning",
                f"{link.name}: {reason} - enter the file password in the hand-off panel",
            )
        else:
            self.logMessage.emit(
                "warning",
                f"{link.name}: {reason} - solve it in the browser and import the session",
            )
        if first and self.settings.notify:
            title = "Password required" if kind == "password" else "Captcha required"
            self.notification.emit(title, f"{link.name}: {reason}")
        self.challengeAdded.emit(link.uid)
        self.challengesChanged.emit()
        if first and auto_open:
            self._open_head_challenge()

    def open_challenge(self, uid: str) -> bool:
        """Open a challenged URL in the user's browser (queue head or manual)."""
        if self._closing:
            return False
        entry = self._challenges.get(uid)
        if entry is None:
            return False
        opener = self.browser_opener
        if opener is None:
            self.logMessage.emit(
                "warning",
                f"{entry.name}: no browser opener is available; open the link yourself",
            )
            return False
        try:
            opened = bool(opener(entry.url))
        except Exception as exc:  # never let a desktop failure break the queue
            log.warning("browser opener failed for %s: %s", entry.name, exc)
            opened = False
        if not opened:
            self.logMessage.emit(
                "warning", f"{entry.name}: could not open the browser; open the link yourself")
            return False
        entry.opened = True
        noun = "password page" if entry.kind == "password" else "captcha"
        self.logMessage.emit("info", f"{entry.name}: opened the {noun} in the browser")
        self.challengesChanged.emit()
        self.challengeOpened.emit(uid)
        return True

    def _open_head_challenge(self) -> None:
        """Hand the oldest captcha to the browser once, so tabs do not pile up.

        A password entry needs no browser and does not block a captcha behind
        it.  Paused/stopped queues keep their entries visible but must not pop
        a browser: a challenge event can arrive just after Pause/Stop.
        """
        if (self._closing or not self._running
                or self.browser_opener is None or not self._challenges):
            return
        head = next((entry for entry in self._ordered_challenges()
                     if entry.kind != "password"), None)
        if head is None or head.opened:
            return
        self.open_challenge(head.uid)

    def resume_challenge(self, uid: str, session: str) -> str:
        """Import cookies and/or a captcha token for a challenged link.

        Returns an empty string on success, or a user-facing reason why the
        hand-off input could not be used.  Cookies and widget tokens stay in
        memory for this link and are never written to ``downloads.json``.
        """
        found = self._index.get(uid)
        if found is None:
            return "That link is no longer in the download list."
        package, link = found
        if link.state != State.CHALLENGE or uid not in self._challenges:
            return "That link is no longer waiting for a captcha."
        entry = self._challenges[uid]
        if entry.kind == "password":
            return "Enter the file password, not session cookies."
        entries, token, error = parse_challenge_input(
            session, entry.url or link.url)
        if error:
            return error
        if entries:
            self._link_cookies[uid] = merge_entries(
                self._link_cookies.get(uid, []), entries)
        if token:
            self._link_captcha_tokens[uid] = token
        self._challenges.pop(uid, None)
        self._invalidate_job_events(uid)
        self._release_stopped(link)
        link.meta.pop("challenge", None)
        link.error = ""
        link.state = State.QUEUED
        link.meta.pop("next_try", None)
        link.meta.pop("attempts", None)
        self._running = True
        self._dirty = True
        self.linkUpdated.emit(uid)
        self.packageUpdated.emit(package.uid)
        if token and entries:
            detail = (f"imported {len(entries)} session cookie(s) and a "
                      "captcha token; resuming")
        elif token:
            detail = "captcha token entered; resuming"
        else:
            detail = f"imported {len(entries)} session cookie(s); resuming"
        self.logMessage.emit("info", f"{link.name}: {detail}")
        self.challengesChanged.emit()
        self.save()
        self._open_head_challenge()
        return ""

    def resume_password(self, uid: str, password: str) -> str:
        """Store a file password in memory and resume the link.

        Returns an empty string on success, or a user-facing reason.  The
        password is never written to ``downloads.json``.
        """
        found = self._index.get(uid)
        if found is None:
            return "That link is no longer in the download list."
        package, link = found
        if link.state != State.CHALLENGE or uid not in self._challenges:
            return "That link is no longer waiting for a password."
        entry = self._challenges[uid]
        if entry.kind != "password":
            return "That link needs a session, not a file password."
        value = password or ""
        if not value.strip():
            return "Enter the file password."
        if len(value) > 200:
            return "That password is too long."
        self._link_passwords[uid] = value
        self._challenges.pop(uid, None)
        self._invalidate_job_events(uid)
        self._release_stopped(link)
        link.meta.pop("challenge", None)
        link.error = ""
        link.state = State.QUEUED
        link.meta.pop("next_try", None)
        link.meta.pop("attempts", None)
        self._running = True
        self._dirty = True
        self.linkUpdated.emit(uid)
        self.packageUpdated.emit(package.uid)
        self.logMessage.emit(
            "info", f"{link.name}: file password entered; resuming")
        self.challengesChanged.emit()
        self.save()
        self._open_head_challenge()
        return ""

    def skip_challenge(self, uid: str) -> bool:
        """Give up on a challenge without counting it as a download failure."""
        found = self._index.get(uid)
        if found is None or uid not in self._challenges:
            return False
        package, link = found
        entry = self._challenges.pop(uid)
        self._link_passwords.pop(uid, None)
        self._link_captcha_tokens.pop(uid, None)
        link.meta.pop("challenge", None)
        link.state = State.FAILED
        password = entry.kind == "password"
        link.error = "password not entered" if password else "captcha not solved"
        link.speed = 0.0
        link.connections = 0
        self._dirty = True
        self.linkUpdated.emit(uid)
        self.packageUpdated.emit(package.uid)
        self.logMessage.emit(
            "info", f"{link.name}: " + ("password prompt skipped" if password
                                         else "captcha skipped"))
        self.challengesChanged.emit()
        self.save()
        self._open_head_challenge()
        return True

    # ------------------------------------------------------------------ batching
    def begin(self) -> None:
        """Group several model changes into one structureChanged signal."""
        self._batch += 1

    def end(self) -> None:
        self._batch = max(0, self._batch - 1)
        if self._batch == 0:
            self.structureChanged.emit()

    def _touch(self) -> None:
        self._dirty = True
        if self._batch == 0:
            self.structureChanged.emit()

    # ------------------------------------------------------------------ adding
    def add_package(self, name: str, *, comment: str = "", folder: str = "") -> Package:
        clean_name = sanitize_filename(name, "Package")
        folder = self._normalise_folder(folder)
        if folder and Path(folder).is_absolute():
            self._remember_root(folder)
        # Identity is name + effective destination.  Two same-name packages
        # pointing at different folders must stay separate instead of silently
        # moving one package's links into the other's folder.
        effective = self._effective_folder(clean_name, folder)
        existing = self.find_package_by_name(clean_name, folder=effective)
        if existing is not None:
            changed = False
            if folder and not existing.folder:
                existing.folder = folder
                changed = True
            if comment and not existing.comment:
                existing.comment = comment
                changed = True
            if changed:
                self._touch()
            return existing
        package = Package(name=clean_name, comment=comment, folder=folder)
        self.packages.append(package)
        self._touch()
        return package

    def _normalise_folder(self, folder: str) -> str:
        """Keep explicit absolute paths; reject ``..`` and unresolvable homes."""
        value, error = resolve_folder(folder)
        if error:
            log.warning("%s: %s", error, folder)
        return value

    def _effective_folder(self, name: str, folder: str) -> str:
        return effective_destination(name, folder,
                                     folder_per_package=self.settings.folder_per_package)

    def find_package_by_name(self, name: str, *, folder: str | None = None) -> Package | None:
        for package in self.packages:
            if package.name != name:
                continue
            if folder is None:
                return package
            if self._effective_folder(package.name, package.folder) == folder:
                return package
        return None

    def add_link(self, package: Package, *, url: str, name: str = "", size: int | None = None,
                 host: str = "", engine: str = "http", comment: str = "", referer: str = "",
                 meta: dict | None = None, priority: int = 0,
                 skip_duplicates: bool = True) -> Link | None:
        self.sync_download_dir()
        if skip_duplicates and url in self.urls_in_queue():
            return None
        if engine == "file":
            path = Path(url)
            actual_size = (path.stat().st_size if path.exists() else None)
            file_size = size if size is not None else actual_size
            link = Link(url=url, name=name or path.name, size=file_size, host="local",
                        engine="file", state=State.SKIPPED,
                        path=str(path), downloaded=file_size or 0,
                        finished=time.time(), comment=comment or "file on disk")
            package.links.append(link)
            self._index[link.uid] = (package, link)
            # Register the local file like a loaded one, so cleanup protection
            # never depends on call order.
            self._taken_paths.add(link.path)
            if path.exists():
                self._remember_final_payload(link.path)
            self._touch()
            return link
        link_meta = dict(meta or {})
        cookie_entries = link_meta.pop("cookies", None)
        if not isinstance(cookie_entries, list):
            cookie_entries = []
        legacy_cookie = str(link_meta.pop("cookie", "") or "")
        if legacy_cookie:
            # Older candidates carried one flattened header. Keep them working
            # by converting each pair into a host-only entry for this URL.
            parts = urlsplit(url)
            host = (parts.hostname or "").lower()
            if host:
                for pair in legacy_cookie.split(";"):
                    name, sep, value = pair.strip().partition("=")
                    if sep and name:
                        cookie_entries.append({
                            "name": name, "value": value, "domain": host,
                            "path": "/", "host_only": True,
                            "secure": parts.scheme.lower() == "https",
                            "expires": 0,
                        })
        if referer:
            link_meta["referer"] = referer
        media = link_meta.get("media")
        name = ts_source_output_name(
            name,
            package.name,
            folder=package.folder,
            content_type=str(link_meta.get("content_type") or ""),
            media_ext=str(media.get("ext") or "") if isinstance(media, dict) else "",
        )
        link = Link(
            url=url,
            name=sanitize_filename(name, "download"),
            size=size,
            host=host or host_label(url),
            engine=engine,
            comment=comment,
            priority=priority,
            meta=link_meta,
        )
        link.path = str(self._dest_for(package, link.name, link.engine))
        self._taken_paths.add(link.path)
        if cookie_entries:
            self._link_cookies[link.uid] = cookie_entries
        package.links.append(link)
        self._index[link.uid] = (package, link)
        self._touch()
        return link

    def add_from_grab(self, name: str, items: list[dict], *, folder: str = "",
                      comment: str = "") -> tuple[Package, int, list[str]]:
        added_uids: list[str] = []
        prepared = prepare_package(self.settings.packagizer_rules, name, folder,
                                   comment, items)
        self.begin()
        try:
            package = self.add_package(prepared.name, comment=prepared.comment,
                                       folder=prepared.folder)
            for item, ready in zip(items, prepared.items):
                link = self.add_link(
                    package,
                    url=item["url"],
                    name=ready.name,
                    size=item.get("size"),
                    host=item.get("host", ""),
                    engine=item.get("engine", "http"),
                    comment=ready.comment,
                    referer=item.get("referer", ""),
                    meta=item.get("meta"),
                )
                if link is not None:
                    added_uids.append(link.uid)
        finally:
            self.end()
        if not added_uids and package in self.packages and not package.links:
            # Every candidate was a duplicate: do not keep an empty package.
            self.packages.remove(package)
            self.structureChanged.emit()
        elif added_uids:
            log.info("added %s link(s) to %s", len(added_uids), package.name)
        return package, len(added_uids), added_uids

    def _dest_candidate(self, package: Package, name: str, *,
                        folder: str = "") -> Path:
        base = Path(self.settings.download_dir).expanduser()
        folder = (self._normalise_folder(folder)
                  or self._normalise_folder(package.folder) or (
                      sanitize_filename(package.name, "package")
                      if self.settings.folder_per_package else ""))
        if folder:
            chosen = Path(folder).expanduser()
            # An explicit per-package folder may be absolute; a relative one is
            # still rooted in the configured download directory.
            target = chosen if chosen.is_absolute() else base / chosen
        else:
            target = base
        return target / sanitize_filename(name, "download")

    def _dest_for(self, package: Package, name: str, engine: str = "", *,
                  folder: str = "") -> Path:
        candidate = self._dest_candidate(package, name, folder=folder)
        if engine == "ytdlp":
            return unique_media_path(candidate, self._taken_paths)
        return unique_path(candidate, self._taken_paths)

    def _dest_for_link(self, package: Package, link: Link) -> Path:
        """Destination for *link*, honoring an explicit folder pinned to it."""
        return self._dest_for(package, link.name, link.engine,
                              folder=link.folder)

    def _choose_target(self, candidate: Path, engine: str,
                       old_path: str) -> Path | None:
        """Pick a free destination near *candidate* without temp-file clashes.

        Reserved paths, existing files and broken symlinks are skipped. A
        candidate whose own temp sidecars exist on disk or match another
        link's reserved path is skipped too, so a move never mixes old, new
        or foreign temp data. The link's own *old_path* is not a collision;
        returning it means no move is needed.
        """
        old_keys = _path_keys(old_path) if old_path else set()
        if old_keys and old_keys & _path_keys(candidate):
            return Path(old_path)
        reserved = set(self._taken_paths)
        if old_path:
            reserved.discard(old_path)
        blocked: set[str] = set()
        choose = unique_media_path if engine == "ytdlp" else unique_path
        while True:
            target = choose(candidate, reserved | blocked)
            if old_keys and old_keys & _path_keys(target):
                return Path(old_path)
            if not target.is_symlink() and not any(
                    str(path) in reserved or path.exists() or path.is_symlink()
                    for path in download_artifacts(str(target), engine)):
                return target
            if str(target) in blocked:
                # The numbered-name limit is exhausted; do not loop forever.
                return None
            blocked.add(str(target))

    @staticmethod
    def _temp_sidecars(path: str, engine: str,
                       cache: dict[Path, list[Path]] | None = None) -> list[Path]:
        """Unfinished temp files a link owns (never the final payload).

        Completed yt-dlp format streams are intermediates waiting for a merge,
        so they count as temp data too; the finalized output at ``path`` never
        matches the artifact naming. Local files own no temp sidecars.
        """
        if not path or engine == "file":
            return []
        return download_artifacts(path, engine, cache=cache)

    def _protected_paths(self, own_paths: set[str],
                         own_uid: str | None = None, *,
                         excluded: set[str] | None = None) -> set[str]:
        """Paths a temp cleanup must never delete.

        This covers the link's own final paths, every reserved path, and the
        final and temp files of other links. A yt-dlp format stream name can
        otherwise collide with another link's payload (for example
        ``movie.f137.mp4`` beside ``movie.mp4``). A batch passes *excluded*
        for the links it is removing so their temp data may be cleaned; the
        folder listing is cached for the whole pass.
        """
        protected = (set(own_paths) | set(self._taken_paths)
                     | set(self._final_payloads))
        skip = set(excluded or ())
        if own_uid:
            skip.add(own_uid)
        entries_cache: dict[Path, list[Path]] = {}

        def add_artifacts(path: str, engine: str) -> None:
            for artifact in self._temp_sidecars(path, engine, entries_cache):
                protected.add(str(artifact))

        for uid, (_package, other) in self._index.items():
            if uid in skip or not other.path:
                continue
            protected.add(other.path)
            add_artifacts(other.path, other.engine)
        for uid, (result_path, _size, _meta) in self._results.items():
            if uid in skip or not result_path:
                continue
            protected.add(result_path)
            found = self._index.get(uid)
            engine = found[1].engine if found is not None else "http"
            add_artifacts(result_path, engine)
        return protected

    @staticmethod
    def _root_key(value: str | Path) -> str:
        """Canonical absolute key for an active download root."""
        text = str(value).strip()
        if not text:
            return ""
        try:
            return str(Path(text).expanduser().resolve(strict=False))
        except (OSError, RuntimeError, ValueError):
            return ""

    @staticmethod
    def _lexical_root(value: str | Path) -> Path | None:
        """Absolute saved root path; None if it now traverses a symlink."""
        text = str(value).strip()
        if not text:
            return None
        try:
            path = Path(text).expanduser()
            lexical = Path(os.path.abspath(path))
            if lexical.resolve(strict=False) != lexical:
                return None
        except (OSError, RuntimeError, ValueError):
            return None
        return lexical

    @classmethod
    def _same_folder(cls, path: str, folder: Path) -> bool:
        """True when *path* is already directly inside *folder*.

        Resolved keys catch the same folder reached through a symlink, so
        choosing it again never looks like a move to another folder.
        """
        if not path:
            return False
        parent = Path(path).parent
        if parent == folder:
            return True
        key = cls._root_key(folder)
        return bool(key) and key == cls._root_key(parent)

    def _append_remembered_root(self, key: str) -> None:
        if key in self._remembered_roots:
            if self._remembered_roots[-1] == key:
                return
            self._remembered_roots.remove(key)
        self._remembered_roots.append(key)
        if len(self._remembered_roots) > _MAX_REMEMBERED_ROOTS:
            del self._remembered_roots[:-_MAX_REMEMBERED_ROOTS]
        self._dirty = True

    def _remember_root(self, value: str | Path) -> None:
        """Keep an active download root for later sweeps, newest last.

        Active roots may be configured as symlinks, so they resolve to their
        current target. Saved roots use ``_remember_saved_root`` instead.
        """
        key = self._root_key(value)
        if key:
            self._append_remembered_root(key)

    def _remember_saved_root(self, value: str | Path) -> None:
        """Keep a saved root without following a new symlink at its path."""
        path = self._lexical_root(value)
        if path is not None:
            self._append_remembered_root(str(path))

    def _package_download_roots(self) -> list[str]:
        values: list[str] = []
        for package in self.packages:
            folder, _error = resolve_folder(package.folder)
            if not folder:
                continue
            chosen = Path(folder).expanduser()
            if chosen.is_absolute():
                values.append(str(chosen))
        return values

    def _current_download_roots(self) -> list[str]:
        """Download folders currently in use by settings, packages and links."""
        values: list[str] = []
        for scope in (self._deferred_scope, self._destination_scope_at):
            if scope and scope[0]:
                values.append(scope[0])
        configured = str(self.settings.download_dir or "").strip()
        if configured:
            values.append(configured)
        values.extend(self._package_download_roots())
        for _package, link in self.iter_links():
            if link.folder:
                values.append(link.folder)
        return values

    def _remember_current_roots(self) -> None:
        """Record active roots without dropping older ones still in history."""
        for value in self._current_download_roots():
            self._remember_root(value)

    def _download_roots(self) -> list[Path]:
        """Current and remembered download folders the orphan sweep may scan."""
        self._remember_current_roots()
        roots: list[Path] = []
        seen: set[str] = set()
        # Active roots resolve configured folder symlinks. Saved roots must
        # still match their recorded path, so a replaced symlink is skipped.
        for value in self._current_download_roots():
            key = self._root_key(value)
            if key and key not in seen:
                seen.add(key)
                roots.append(Path(key))
        for value in self._remembered_roots:
            path = self._lexical_root(value)
            if path is None:
                continue
            key = str(path)
            if key not in seen:
                seen.add(key)
                roots.append(path)
        return roots

    # ------------------------------------------------------------------ destinations
    def _destination_scope(self) -> tuple[str, bool]:
        """Settings that decide where a folder-relative destination points."""
        return (str(Path(self.settings.download_dir).expanduser()),
                bool(self.settings.folder_per_package))

    @staticmethod
    def _package_follows_download_dir(package: Package) -> bool:
        """True when the package folder is relative to the download folder."""
        folder = (package.folder or "").strip()
        if not folder:
            return True
        try:
            return not Path(folder).expanduser().is_absolute()
        except (OSError, RuntimeError, ValueError):
            return True

    #: States whose partial data has not been published yet.  Finished files
    #: stay where they are; active jobs keep their open partial file.
    RETARGET_STATES = (State.QUEUED, State.PAUSED, State.FAILED, State.CHALLENGE,
                       State.UNVERIFIED, State.OFFLINE)
    #: Unfinished links whose partial data can move to another folder.
    #: Active links pause first; their move runs once the job thread ends.
    CHANGE_LOCATION_STATES = (State.ACTIVE, State.QUEUED, State.PAUSED,
                              State.FAILED, State.CHALLENGE, State.OFFLINE)

    def sync_download_dir(self) -> bool:
        """Retarget unfinished downloads after the download folder changes.

        Temporary files live beside the final destination.  When the download
        folder (or the per-package-folder choice) changes, pending links that
        follow it get a new destination under the new folder and any existing
        partial files move with them.  Absolute per-package folders, active
        jobs and finished downloads keep their paths.
        """
        scope = self._destination_scope()
        if scope == self._destination_scope_at:
            return False
        previous_scope = self._destination_scope_at
        if previous_scope and previous_scope[0]:
            self._remember_saved_root(previous_scope[0])
        self._destination_scope_at = scope
        if scope and scope[0]:
            self._remember_root(scope[0])
        self._dirty = True
        retargeted = 0
        deferred: set[str] = set()
        for package in list(self.packages):
            if not self._package_follows_download_dir(package):
                continue
            for link in list(package.links):
                if link.folder:
                    # The user chose this link's folder; a global folder
                    # change must not pull it back to the new default.
                    continue
                if link.uid in self._jobs or link.state == State.ACTIVE:
                    # An active job keeps its open partial file; move it when
                    # the job ends (pause, failure or next tick after finish).
                    if link.state in self.RETARGET_STATES or link.state == State.ACTIVE:
                        deferred.add(link.uid)
                    continue
                if link.state not in self.RETARGET_STATES:
                    continue
                ok, moved = self._retarget_link(package, link)
                if not ok:
                    deferred.add(link.uid)
                elif moved:
                    retargeted += 1
        if deferred:
            self._deferred_retarget = deferred
            self._deferred_scope = previous_scope
        else:
            self._deferred_retarget.clear()
            self._deferred_scope = None
        self.save()
        self._report_retargets(retargeted)
        return retargeted > 0

    def _commit_relocation(self, package: Package, link: Link, target: Path,
                           old_path: str) -> bool:
        """Move one link's partial files and publish its new destination.

        The old path stays reserved until the move succeeds, so a failed move
        never releases the link's current destination.
        """
        if old_path and not self._move_partials(old_path, target, link.engine):
            return False
        if old_path:
            self._taken_paths.discard(old_path)
        link.path = str(target)
        self._taken_paths.add(link.path)
        self.linkUpdated.emit(link.uid)
        self.packageUpdated.emit(package.uid)
        return True

    def _retarget_link(self, package: Package, link: Link) -> tuple[bool, bool]:
        """Move one unfinished link (and its temp files) to its new folder.

        Returns ``(ok, moved)``: ``ok`` is False when partial files could not
        be moved and the link must stay on its old destination for a retry.
        """
        old_path = link.path
        candidate = self._dest_candidate(package, link.name, folder=link.folder)
        target = self._choose_target(candidate, link.engine, old_path)
        if target is None:
            return False, False
        if old_path and str(target) == old_path:
            return True, False
        if not self._commit_relocation(package, link, target, old_path):
            return False, False
        return True, True

    def _report_retargets(self, retargeted: int) -> None:
        if not retargeted:
            return
        if self._batch == 0:
            self.structureChanged.emit()
        self.logMessage.emit(
            "info",
            f"Download folder changed; {retargeted} pending download(s) now use "
            f"{Path(self.settings.download_dir).expanduser()}",
        )

    def _retry_deferred_retargets(self) -> None:
        """Retarget links that were active when the download folder changed."""
        if not self._deferred_retarget:
            return
        retargeted = 0
        for uid in list(self._deferred_retarget):
            found = self._index.get(uid)
            if found is None:
                self._deferred_retarget.discard(uid)
                continue
            package, link = found
            if link.state in (State.FINISHED, State.SKIPPED, State.EXTRACTING):
                self._deferred_retarget.discard(uid)
                continue
            if link.folder:
                # A pinned location must not follow the global folder change.
                self._deferred_retarget.discard(uid)
                continue
            if link.uid in self._jobs or link.state not in self.RETARGET_STATES:
                continue
            if not self._package_follows_download_dir(package):
                self._deferred_retarget.discard(uid)
                continue
            ok, moved = self._retarget_link(package, link)
            if not ok:
                # A stale file or permission error blocks the move; retry on
                # later ticks instead of silently stranding the temp data.
                continue
            self._deferred_retarget.discard(uid)
            if moved:
                retargeted += 1
        if retargeted or not self._deferred_retarget:
            if not self._deferred_retarget:
                self._deferred_scope = None
            self._dirty = True
            self.save()
            self._report_retargets(retargeted)

    @staticmethod
    def _move_partials(old_path: str, new_path: Path, engine: str) -> bool:
        """Move a link's partial files beside its new destination.

        Returns False (leaving the old destination in place) when a file
        cannot be moved, so resume data is never split across folders.
        """
        pairs = partial_sidecar_targets(old_path, str(new_path), engine)
        if not pairs:
            return True
        moved: list[tuple[Path, Path]] = []
        try:
            new_path.parent.mkdir(parents=True, exist_ok=True)
            for source, target in pairs:
                if target.exists() or target.is_symlink():
                    raise OSError(f"partial file already exists: {target}")
                try:
                    shutil.move(str(source), str(target))
                except (OSError, shutil.Error):
                    if source.exists():
                        _remove_temp_path(target)
                    raise
                moved.append((source, target))
        except (OSError, shutil.Error):
            for source, target in reversed(moved):
                try:
                    shutil.move(str(target), str(source))
                except (OSError, shutil.Error):
                    pass
            return False
        return True

    def can_change_location(self, uid: str) -> bool:
        """True when the link is unfinished and can move to another folder.

        A running download is included: it pauses first so its partial file is
        complete, then moves and resumes from the new folder.
        """
        found = self._index.get(uid)
        if found is None:
            return False
        link = found[1]
        return link.state in self.CHANGE_LOCATION_STATES

    def _move_link_to_folder(self, package: Package, link: Link,
                             target_dir: Path) -> tuple[bool, bool]:
        """Move one link and its partial files into *target_dir*.

        Returns ``(ok, moved)``: ``ok`` is False when partial files could not
        be moved, and ``moved`` is False when the link already sits in
        *target_dir*.
        """
        old_path = link.path
        if self._same_folder(old_path, target_dir):
            return True, False
        candidate = target_dir / sanitize_filename(link.name, "download")
        target = self._choose_target(candidate, link.engine, old_path)
        if target is None or not self._commit_relocation(
                package, link, target, old_path):
            return False, False
        return True, True

    def _resume_after_move(self, link: Link) -> bool:
        """Queue a link that was active before its location changed."""
        if self._closing or link.uid in self._stopped:
            return False
        if link.state == State.ACTIVE:
            # No job is running for this link any more.
            link.state = State.PAUSED
        if link.state != State.PAUSED:
            # Queued, failed and offline links already carry their own retry
            # decision (for example an auto-retry delay); do not clear it.
            return False
        if not self._queue_link(link):
            return False
        found = self._index.get(link.uid)
        self.linkUpdated.emit(link.uid)
        if found is not None:
            self.packageUpdated.emit(found[0].uid)
        self._dirty = True
        return True

    def _cancel_pending_resume(self, uids: list[str] | None = None) -> None:
        """Keep deferred location moves but do not resume them automatically."""
        if not self._pending_moves:
            return
        if uids is None:
            for uid, (target_dir, _resume) in list(self._pending_moves.items()):
                self._pending_moves[uid] = (target_dir, False)
            return
        for uid in uids:
            pending = self._pending_moves.get(uid)
            if pending is not None and pending[1]:
                self._pending_moves[uid] = (pending[0], False)

    def _request_pause_for_move(self, uid: str, target_dir: Path) -> None:
        """Pause one running link so its partial files can move safely.

        The move runs later from ``_process_pending_moves`` after the job
        thread has ended, so no worker can still write to the old `.part`.
        """
        found = self._index.get(uid)
        if found is None:
            return
        _package, link = found
        previous = self._pending_moves.get(uid)
        resume = ((previous is not None and previous[1])
                  or (link.state == State.ACTIVE and uid not in self._stopped))
        self._pending_moves[uid] = (target_dir, resume)
        job = self._jobs.get(uid)
        if job is None:
            return
        self._restart_after_job.discard(uid)
        job.request_stop(pause=True)
        if link.state in self.NON_PAUSABLE_STATES:
            # A challenged link is no longer transferable; the move runs once
            # the winding-down job clears its thread.
            return
        if self._is_finalising(job):
            # Let the last bytes publish: done settles as Finished and cancels
            # the move. If the final check stops instead, the link ends Paused
            # and the move runs after the thread ends.
            return
        self._settle_results()
        found = self._index.get(uid)
        if found is not None and found[1].state == State.ACTIVE:
            # Only a running transfer needs a temporary Paused state. Queued,
            # paused or failed links keep their own state (and retry timer)
            # until the job thread ends and the move runs.
            self._set_state(uid, State.PAUSED)

    def _discard_deferred_retarget(self, uid: str) -> None:
        """Drop a link from a deferred folder retarget and settle its scope."""
        if uid not in self._deferred_retarget:
            return
        self._deferred_retarget.discard(uid)
        if not self._deferred_retarget:
            self._deferred_scope = None
            self._dirty = True

    def _set_link_folder(self, link: Link, folder: str) -> None:
        """Pin *link* to the folder chosen for it."""
        if link.folder != folder:
            link.folder = folder
            self._dirty = True

    def _report_location_move_failure(self, link: Link, target_dir: Path,
                                      message: str, *,
                                      state: str = "") -> None:
        """Record a failed location move in the structured agent log."""
        details = {"name": link.name, "path": link.path,
                   "folder": str(target_dir)}
        if state:
            details["state"] = state
        self._report_failure(
            message, code="location_move_failed", link_uid=link.uid,
            details=details,
        )

    def _relocate_link(self, uid: str, target_dir: Path, *,
                       resume: bool = False) -> str:
        """Move one unfinished link to *target_dir* and resume it if asked.

        Returns ``"moved"``, ``"unchanged"`` or ``"failed"``. A failed move
        keeps the old path and resumes the download there when it was active.
        """
        found = self._index.get(uid)
        if found is None:
            return "failed"
        package, link = found
        self._discard_deferred_retarget(uid)
        ok, moved = self._move_link_to_folder(package, link, target_dir)
        if not ok:
            message = f"{link.name}: could not move partial files to {target_dir}"
            if not self._closing:
                self.logMessage.emit("warning", message)
            self._report_location_move_failure(link, target_dir, message)
            outcome = "failed"
        else:
            self._set_link_folder(link, str(target_dir))
            if moved:
                self._remember_root(target_dir)
                self._dirty = True
            outcome = "moved" if moved else "unchanged"
        if resume:
            self._resume_after_move(link)
        return outcome

    def _process_pending_moves(self) -> None:
        """Move links whose active job has stopped, then resume them."""
        if not self._pending_moves:
            return
        moved = 0
        targets: dict[Path, int] = {}
        changed = False
        for uid, (target_dir, resume) in list(self._pending_moves.items()):
            found = self._index.get(uid)
            if found is None:
                self._pending_moves.pop(uid, None)
                continue
            _package, link = found
            if uid in self._jobs:
                continue
            if link.state in (State.FINISHED, State.SKIPPED, State.EXTRACTING,
                              State.UNVERIFIED):
                self._pending_moves.pop(uid, None)
                same_folder = self._same_folder(link.path, target_dir)
                if not same_folder:
                    state_name = str(link.state)
                    message = (
                        f"{link.name}: download is {state_name} before it "
                        f"could change location to {target_dir}"
                    )
                    if not self._closing:
                        self.logMessage.emit("warning", message)
                    self._report_location_move_failure(
                        link, target_dir, message, state=state_name)
                continue
            if link.state not in self.CHANGE_LOCATION_STATES:
                self._pending_moves.pop(uid, None)
                continue
            self._pending_moves.pop(uid, None)
            outcome = self._relocate_link(uid, target_dir, resume=resume)
            if outcome == "moved":
                moved += 1
                targets[target_dir] = targets.get(target_dir, 0) + 1
            if outcome in ("moved", "unchanged") or (resume and outcome == "failed"):
                changed = True
        if changed and not self._closing:
            self.save()
        if not self._closing:
            for target_dir, count in targets.items():
                self.logMessage.emit(
                    "info",
                    f"Moved {count} unfinished download(s) to {target_dir}")

    def change_link_location(self, uids: list[str], folder: str, *,
                             outcomes: dict[str, str] | None = None) -> int:
        """Move unfinished links and their temp files to *folder*.

        The final destination changes too, so a later resume writes beside the
        moved partial files. An active download pauses safely; its move runs
        after the job stops, then the download resumes in the new folder.
        Finished and unverified links stay put. When *outcomes* is given, each
        UID maps to ``moved``, ``pending``, ``unchanged``, ``failed`` or
        ``skipped``.
        """
        value = self._normalise_folder(folder)
        if not value:
            self.logMessage.emit("warning", "Choose a valid download location")
            if outcomes is not None:
                for uid in dict.fromkeys(uids):
                    outcomes[uid] = "failed"
            return 0
        chosen = Path(value).expanduser()
        base = Path(self.settings.download_dir).expanduser()
        target_dir = chosen if chosen.is_absolute() else base / chosen
        # Store the chosen folder as an absolute path so a later global
        # download folder change cannot re-root or move it.
        target_dir = Path(os.path.abspath(target_dir))
        moved = 0
        pinned = False
        pending: set[str] = set()
        for uid in dict.fromkeys(uids):
            found = self._index.get(uid)
            if found is None:
                if outcomes is not None:
                    outcomes[uid] = "skipped"
                continue
            _package, link = found
            if not self.can_change_location(uid):
                if outcomes is not None:
                    outcomes[uid] = "skipped"
                self.logMessage.emit(
                    "warning",
                    f"{link.name}: only unfinished downloads can change location")
                continue
            old_path = link.path
            if self._same_folder(old_path, target_dir):
                # Already there: pin this folder and cancel any pending move.
                previous = self._pending_moves.pop(uid, None)
                self._discard_deferred_retarget(uid)
                if link.folder != str(target_dir):
                    self._set_link_folder(link, str(target_dir))
                    pinned = True
                if previous is not None and previous[1]:
                    if uid in self._jobs:
                        # Wait for the winding-down job to settle first. A
                        # finalising job may still publish its result, and
                        # queueing now would discard it.
                        self._pending_moves[uid] = (target_dir, True)
                    else:
                        self._resume_after_move(link)
                if outcomes is not None:
                    outcomes[uid] = "unchanged"
                continue
            if uid in self._jobs:
                self._request_pause_for_move(uid, target_dir)
                if link.state in self.CHANGE_LOCATION_STATES:
                    pending.add(uid)
                    if outcomes is not None:
                        outcomes[uid] = "pending"
                elif outcomes is not None:
                    outcomes[uid] = "skipped"
                continue
            previous = self._pending_moves.pop(uid, None)
            resume = ((link.state == State.ACTIVE and uid not in self._stopped)
                      or bool(previous and previous[1]))
            result = self._relocate_link(uid, target_dir, resume=resume)
            if outcomes is not None:
                outcomes[uid] = result
            if result == "moved":
                moved += 1
        self._process_pending_moves()
        accepted_pending = sum(1 for uid in pending
                               if uid in self._pending_moves)
        if moved or pinned or accepted_pending:
            self._dirty = True
            self.save()
        if moved:
            self.logMessage.emit(
                "info", f"Moved {moved} unfinished download(s) to {target_dir}")
        if accepted_pending:
            self.logMessage.emit(
                "info",
                f"Moving {accepted_pending} active download(s) to {target_dir} after pausing")
        return moved + accepted_pending

    def apply_auto_retry(self) -> int:
        """Queue failed links now when automatic retry is on."""
        if not self.settings.auto_retry_failed:
            return 0
        queued = 0
        for uid, (package, link) in list(self._index.items()):
            if link.state != State.FAILED or uid in self._stopped or uid in self._jobs:
                continue
            if not self._queue_link(link):
                continue
            queued += 1
            self.linkUpdated.emit(uid)
            self.packageUpdated.emit(package.uid)
        if queued:
            self._running = True
            self._dirty = True
            self.logMessage.emit(
                "info", f"Automatic retry queued {queued} failed download(s)")
            self.save()
        return queued

    def set_auto_retry_enabled(self, enabled: bool) -> int:
        """Turn automatic retry on (queue failures) or off (cancel waits)."""
        self.settings.auto_retry_failed = bool(enabled)
        if enabled:
            return self.apply_auto_retry()
        return self.cancel_auto_retries()

    def cancel_auto_retries(self) -> int:
        """Stop links that are waiting for a delayed automatic retry."""
        cancelled = 0
        for uid, (package, link) in list(self._index.items()):
            if (link.state != State.QUEUED or uid in self._jobs
                    or uid in self._stopped
                    or not link.meta.get("auto_retry")):
                continue
            link.meta.pop("auto_retry", None)
            link.meta.pop("next_try", None)
            self._finalise_failure(link, link.error or "download failed")
            self.linkUpdated.emit(uid)
            self.packageUpdated.emit(package.uid)
            cancelled += 1
        if cancelled:
            self._dirty = True
            self.logMessage.emit(
                "info", f"Automatic retry stopped for {cancelled} download(s)")
            self.save()
        return cancelled

    # ------------------------------------------------------------------ control
    def start_all(self) -> None:
        self.sync_download_dir()
        self._running = True
        self._dirty = True
        changed = False
        for _package, link in self._index.values():
            changed = self._queue_link(link) or changed
        if changed:
            self.structureChanged.emit()
        self.logMessage.emit("info", "Downloads started")

    def pause_all(self) -> None:
        # A job may have finished its bytes while its done event is still
        # queued; apply that completion before pausing anything.
        self._drain_events(10000)
        self._settle_results()
        self._cancel_pending_resume()
        self._running = False
        self._dirty = True
        for uid, job in list(self._jobs.items()):
            found = self._index.get(uid)
            if found and found[1].state in self.NON_PAUSABLE_STATES:
                continue
            self._restart_after_job.discard(uid)
            if self._is_finalising(job):
                # Record the intent; the engine ignores it once bytes are
                # complete, but an incomplete final check can still stop.
                job.request_stop(pause=True)
                continue
            job.request_stop(pause=True)
            self._settle_results()
            found = self._index.get(uid)
            if found and found[1].state in self.NON_PAUSABLE_STATES:
                continue
            self._set_state(uid, State.PAUSED)
        self._settle_results()
        for _package, link in self._index.values():
            if link.state == State.QUEUED:
                link.state = State.PAUSED
        self.logMessage.emit("info", "Downloads paused")

    def stop_all(self) -> None:
        self._drain_events(10000)
        self._settle_results()
        self._cancel_pending_resume()
        self._running = False
        self._dirty = True
        for uid in list(self._jobs):
            self._stop_link(uid)
        # Waiting links have no job to stop. Hold every non-terminal link the
        # queue could schedule; otherwise a later Start of one link would also
        # let links that were waiting Queued run again.
        for _package, link in list(self._index.values()):
            if link.uid in self._jobs:
                continue
            self._stop_link(link.uid)
        self._settle_results()
        self.logMessage.emit("info", "Downloads stopped")

    def start_links(self, uids: list[str]) -> None:
        self.sync_download_dir()
        self._running = True
        self._dirty = True
        for uid in uids:
            found = self._index.get(uid)
            if not found:
                continue
            _package, link = found
            if self._queue_link(link):
                self.linkUpdated.emit(uid)

    #: States a pause/stop must never demote: the payload is already the one
    #: verified output (extraction continues and settles as Finished), or the
    #: link is waiting for a captcha hand-off (the queue owns its state).
    NON_PAUSABLE_STATES = (State.FINISHED, State.SKIPPED, State.UNVERIFIED,
                           State.EXTRACTING, State.CHALLENGE)

    @staticmethod
    def _is_finalising(job) -> bool:
        """True while valid bytes are being published but no result exists yet."""
        return bool(getattr(job, "finalising", False)) and getattr(job, "completed", None) is None

    def _next_job_token(self) -> int:
        self._job_seq += 1
        return self._job_seq

    def _invalidate_job_events(self, uid: str) -> None:
        """Drop pending events and results from a superseded job attempt."""
        self._event_tokens.pop(uid, None)
        pending = self._results.get(uid)
        if getattr(pending, "job_token", None) is not None:
            self._results.pop(uid, None)

    def _restart_finalising_link(self, uid: str) -> None:
        """Queue a fresh attempt after a stopped finalising job did not finish."""
        found = self._index.get(uid)
        if not found:
            return
        _package, link = found
        link.error = ""
        link.meta.pop("next_try", None)
        link.meta.pop("attempts", None)
        self._set_state(uid, State.QUEUED)

    def _release_stopped(self, link: Link) -> None:
        """Release a manual Stop so Start, completion or removal can proceed."""
        self._stopped.discard(link.uid)
        if link.meta.pop(_MANUAL_STOP_META, None) is not None:
            self._dirty = True

    def _mark_stopped(self, link: Link) -> None:
        """Hold a user-stopped link in Queued until a deliberate Start.

        The queue may stay running for other links, so Queued alone is not
        enough: without this hold the scheduler would fetch the page again
        and a wait-limit error from that retry would replace the clean
        stopped state.  A stopped link shows no error and no retry timer.
        The flag is saved in meta so a restart keeps the link stopped.
        """
        self._stopped.add(link.uid)
        self._restart_after_job.discard(link.uid)
        link.meta[_MANUAL_STOP_META] = True
        link.error = ""
        link.meta.pop("next_try", None)
        link.meta.pop("attempts", None)
        self._dirty = True

    def _stop_link(self, uid: str) -> None:
        """Stop one Active, Queued or move-paused link; hold it until Start.

        A link paused briefly for a location change keeps its pending move
        but must not resume when that move finishes.
        """
        found = self._index.get(uid)
        if not found:
            return
        _package, link = found
        if link.state == State.PAUSED and uid in self._pending_moves:
            # A location change paused this link briefly; keep the Stop hold
            # so it does not resume until a deliberate Start.
            self._cancel_pending_resume([uid])
            self._restart_after_job.discard(uid)
            job = self._jobs.get(uid)
            if job is not None:
                job.request_stop(pause=False)
            self._mark_stopped(link)
            self._set_state(uid, State.QUEUED)
            return
        if link.state not in (State.ACTIVE, State.QUEUED):
            return
        job = self._jobs.get(uid)
        if job is not None:
            if self._is_finalising(job):
                # Hold the link but keep Active while the last bytes are
                # published: done must still settle as Finished. If the
                # final check stops instead, the held stopped event moves
                # the link to Queued without a retry or an error.
                self._mark_stopped(link)
                job.request_stop(pause=False)
                return
            job.request_stop(pause=False)
            self._settle_results()
            found = self._index.get(uid)
            if not found:
                return
            _package, link = found
            if link.state not in (State.ACTIVE, State.QUEUED):
                return
        if link.uid in self._stopped and link.state == State.QUEUED:
            return
        self._mark_stopped(link)
        self._set_state(uid, State.QUEUED)

    def pause_links(self, uids: list[str]) -> None:
        # Apply a completion that is already queued: a pause at the completion
        # boundary must settle as Finished, not overwrite it with Paused.
        self._drain_events(10000)
        self._settle_results()
        self._cancel_pending_resume(uids)
        for uid in uids:
            found = self._index.get(uid)
            if found and found[1].state in self.NON_PAUSABLE_STATES:
                continue
            self._restart_after_job.discard(uid)
            job = self._jobs.get(uid)
            if job:
                if self._is_finalising(job):
                    job.request_stop(pause=True)
                    continue
                job.request_stop(pause=True)
                self._settle_results()
            found = self._index.get(uid)
            if found and found[1].state in self.NON_PAUSABLE_STATES:
                continue
            self._set_state(uid, State.PAUSED)
        self._settle_results()

    def stop_links(self, uids: list[str]) -> None:
        self._drain_events(10000)
        self._settle_results()
        self._cancel_pending_resume(uids)
        for uid in uids:
            self._stop_link(uid)
        self._settle_results()

    def force_start(self, uids: list[str]) -> None:
        self.sync_download_dir()
        self._running = True
        self._dirty = True
        for uid in uids:
            found = self._index.get(uid)
            if not found:
                continue
            _package, link = found
            if self._queue_link(link, allow_queued=True, priority=1):
                self.linkUpdated.emit(uid)
        self.structureChanged.emit()

    def _queue_link(self, link: Link, *, allow_queued: bool = False,
                    priority: int | None = None) -> bool:
        """Queue a link for a deliberate start, remembering verification intent."""
        # An explicit Start releases a manual Stop on this link, including
        # Start All on a Queued link held by an earlier Stop.
        was_stopped = link.uid in self._stopped
        self._release_stopped(link)
        states = (State.PAUSED, State.FAILED, State.OFFLINE, State.UNVERIFIED)
        if allow_queued:
            states += (State.QUEUED,)
        if link.state not in states:
            if was_stopped and link.state == State.QUEUED:
                # The released link will be scheduled again; ignore events
                # from the old job that is still winding down.
                self._invalidate_job_events(link.uid)
            elif (was_stopped and link.state == State.ACTIVE
                    and link.uid in self._jobs):
                # Stop left a finalising job Active. Remember Start so a
                # failed final check still restarts the link, while a done
                # event can finish it normally.
                self._restart_after_job.add(link.uid)
                self._dirty = True
            return False
        # A new explicit start supersedes any old job events for this link.
        self._invalidate_job_events(link.uid)
        if link.state == State.UNVERIFIED:
            # Persisted until the job finishes so pause/retry keep verifying.
            link.meta["verify"] = True
            # The old file's bytes are not this download's progress.
            link.downloaded = 0
            link.finished = None
        if priority is not None:
            link.priority = priority
        link.state = State.QUEUED
        link.error = ""
        # A deliberate restart gets the full retry budget back.
        link.meta.pop("next_try", None)
        link.meta.pop("attempts", None)
        link.meta.pop("auto_retry", None)
        return True

    def _set_state(self, uid: str, state: str) -> None:
        found = self._index.get(uid)
        if not found:
            return
        _package, link = found
        link.state = state
        self._dirty = True
        if state not in (State.ACTIVE, State.EXTRACTING):
            link.speed = 0.0
            link.connections = 0
        self.linkUpdated.emit(uid)
        self.packageUpdated.emit(_package.uid)

    # ------------------------------------------------------------------ removal
    def remove_links(self, uids: list[str], *, delete_files: bool = False) -> None:
        # Capture absolute package folders before an empty package disappears.
        for folder in self._package_download_roots():
            self._remember_root(folder)
        removed_packages: set[str] = set()
        challenge_removed = False
        affected_sets: list[tuple[Path, tuple[str, str]]] = []
        removing = {uid for uid in uids if uid in self._index}
        # One protection snapshot for the whole batch: every kept link's final
        # and temp files stay safe, while links being removed may clean their
        # own temp data. This avoids an O(N^2) folder scan per removal.
        protected = self._protected_paths(set(), excluded=removing)
        # Removed links can still own final payloads (a local-file link or a
        # recorded result). A co-removed link's temp cleanup must never delete
        # those files, so keep every batch member's final path protected.
        for uid in removing:
            _package, other = self._index[uid]
            if other.path:
                protected.add(other.path)
            result = self._results.get(uid)
            if result and result[0]:
                protected.add(result[0])
        for uid in uids:
            found = self._index.pop(uid, None)
            if not found:
                continue
            package, link = found
            key = volume_key(self._volume_name(link))
            if key is not None and link.path:
                affected_sets.append((Path(link.path).parent, key))
            self._link_cookies.pop(uid, None)
            self._link_passwords.pop(uid, None)
            self._link_captcha_tokens.pop(uid, None)
            self._deferred_retarget.discard(uid)
            self._pending_moves.pop(uid, None)
            if not self._deferred_retarget:
                self._deferred_scope = None
            challenge_removed = (self._challenges.pop(uid, None) is not None
                                 or challenge_removed)
            job = self._jobs.pop(uid, None)
            if job is not None:
                job.request_cancel()
                thread = self._threads.get(uid)
                if thread is not None:
                    thread.join(timeout=2.0)
                self._threads.pop(uid, None)
            self._job_tokens.pop(uid, None)
            self._event_tokens.pop(uid, None)
            self._restart_after_job.discard(uid)
            self._settled.discard(uid)
            self._release_stopped(link)
            self._results.pop(uid, None)
            self._notified_failures.discard(uid)
            if delete_files and link.path:
                target = Path(link.path).expanduser()
                recorded = self._final_payload_folders.get(link.path)
                current = _folder_id(target)
                present = target.exists() or target.is_symlink()
                if recorded is not None and current != recorded:
                    # The folder is gone or now points at another filesystem,
                    # such as the mount point of an absent drive. The path is
                    # not ours to delete now; wait for the recorded folder.
                    self._schedule_pending_deletion(link.path)
                    self.logMessage.emit(
                        "info",
                        f"{link.name}: delete waits for the drive to return")
                elif not present:
                    self._forget_final_payload(link.path)
                elif target.is_dir() and not target.is_symlink():
                    # A directory payload is not a file to delete.
                    self._remember_final_payload(link.path)
                else:
                    try:
                        target.unlink(missing_ok=True)
                    except OSError:
                        # The file is present but could not be deleted (for
                        # example a read-only folder). Retry on a later tick.
                        if self._schedule_pending_deletion(link.path):
                            self.logMessage.emit(
                                "info",
                                f"{link.name}: delete failed; will retry")
                        else:
                            self.logMessage.emit(
                                "warning", f"{link.name}: delete failed")
                    else:
                        self._forget_final_payload(link.path)
                for path in self._temp_sidecars(link.path, link.engine):
                    if str(path) not in protected:
                        _remove_temp_path(path)
            elif link.path:
                # Removing a link from the list always discards its unfinished
                # temp data; the final payload stays unless delete_files is set.
                if Path(link.path).exists():
                    self._remember_final_payload(link.path)
                for path in self._temp_sidecars(link.path, link.engine):
                    if str(path) not in protected:
                        _remove_temp_path(path)
            if link.path:
                self._taken_paths.discard(link.path)
            package.links.remove(link)
            if not package.links:
                removed_packages.add(package.uid)
        if removed_packages:
            self.packages = [package for package in self.packages if package.uid not in removed_packages]
        self.structureChanged.emit()
        self.save()
        if challenge_removed:
            self.challengesChanged.emit()
            if not self._closing:
                self._open_head_challenge()
        # A removed volume will never arrive; a set still waiting on it must
        # not keep claiming that it is downloading.
        self._recheck_sets(affected_sets)

    def remove_finished(self) -> int:
        """Remove finished, already-present and offline links from the list.

        Failed downloads are deliberately left alone: they keep any resumable
        temp files and stay visible until the user removes them from the
        download list.
        """
        uids = [link.uid for _package, link in self._index.values()
                if link.state in (State.FINISHED, State.SKIPPED, State.UNVERIFIED,
                                  State.OFFLINE)]
        self.remove_links(uids, delete_files=False)
        return len(uids)

    def remove_failed(self) -> int:
        """Remove all failed downloads and delete their temporary files.

        Also sweeps orphaned temp sidecars from the app's download roots.
        """
        return self.clean_errors().failed_links

    def _remember_final_payload(self, path: str) -> None:
        """Protect a finished payload and record its folder id if new."""
        if not path:
            return
        self._final_payloads.add(path)
        if path in self._final_payload_folders:
            # Never replace a saved id: a same-name file on a mount point
            # is not the payload.
            return
        try:
            expanded = Path(path).expanduser()
            present = expanded.exists() or expanded.is_symlink()
        except (OSError, RuntimeError, ValueError):
            return
        if not present:
            return
        folder = _folder_id(expanded)
        if folder is not None:
            self._final_payload_folders[path] = folder
            self._dirty = True

    def _forget_final_payload(self, path: str) -> None:
        """Drop a saved payload path, its folder id and any pending delete."""
        self._final_payloads.discard(path)
        self._final_payload_folders.pop(path, None)
        self._pending_deletions.discard(path)
        self._dirty = True

    def _schedule_pending_deletion(self, path: str) -> bool:
        """Protect a payload and queue its delete when a folder id is known."""
        self._remember_final_payload(path)
        self._dirty = True
        if path not in self._final_payload_folders:
            return False
        self._pending_deletions.add(path)
        return True

    def _process_pending_deletions(self) -> None:
        """Delete payloads whose folder returned, or forget them when gone.

        The recorded folder id must match the payload folder before the delete
        runs: a mount-point folder with another id is not the drive. A pending
        path without a folder id is cancelled and stays protected. A path
        reclaimed by a new link or result is left to it. Directories are
        never deleted.
        """
        if not self._pending_deletions:
            return
        for raw in list(self._pending_deletions):
            if (raw in self._taken_paths
                    or any(result[0] == raw
                           for result in self._results.values())):
                # A new link or result now owns the path: stop the pending
                # delete, but keep the payload protected.
                self._pending_deletions.discard(raw)
                self._dirty = True
                continue
            recorded = self._final_payload_folders.get(raw)
            if recorded is None:
                # Without a folder id, a mount-point file cannot be told
                # from the payload: cancel the delete and keep protection.
                self._pending_deletions.discard(raw)
                self._dirty = True
                continue
            try:
                target = Path(raw).expanduser()
                if _folder_id(target) != recorded:
                    continue
                if not (target.exists() or target.is_symlink()):
                    # The payload is gone from its recorded folder.
                    self._forget_final_payload(raw)
                    continue
                if target.is_dir() and not target.is_symlink():
                    # A directory is not a payload file: stop retrying, but
                    # keep the path protected.
                    self._pending_deletions.discard(raw)
                    self._dirty = True
                    continue
                target.unlink()
            except (OSError, RuntimeError, ValueError):
                continue
            self._forget_final_payload(raw)
            self.logMessage.emit(
                "info", f"{target.name}: pending delete done")

    def _prune_final_payloads(self) -> None:
        """Forget saved payloads that are gone from the same folder.

        A missing folder can be an unmounted drive, so its entries stay. A
        mount-point folder can also still exist while its drive is away; its
        folder id then differs from the id recorded when the payload was
        present, so the entry also stays. A saved folder id is never replaced,
        because a same-name file on a mount point is not the payload.
        """
        for raw in list(self._final_payloads):
            if raw in self._pending_deletions:
                continue
            recorded = self._final_payload_folders.get(raw)
            try:
                path = Path(raw).expanduser()
                if path.exists() or path.is_symlink():
                    self._remember_final_payload(raw)
                elif recorded is not None and _folder_id(path) == recorded:
                    self._forget_final_payload(raw)
            except (OSError, RuntimeError, ValueError):
                pass

    def prepare_clean_errors(self) -> CleanupRequest:
        """Remove failed links and snapshot what the orphan sweep must keep."""
        self._prune_final_payloads()
        roots = self._download_roots()
        uids = [link.uid for _package, link in self._index.values()
                if link.state == State.FAILED]
        self.remove_links(uids, delete_files=False)
        return CleanupRequest(failed_links=len(uids), roots=roots,
                              protected=self._protected_paths(set()))

    def apply_clean_errors(self, request: CleanupRequest,
                           sweep: OrphanSweepPlan) -> CleanupReport:
        """Delete a planned sweep with a fresh protection set.

        Call this on the manager thread after the background walk.
        """
        removed, remaining = apply_orphan_temp_sweep(
            request.roots, self._protected_paths(set()), sweep)
        return CleanupReport(failed_links=request.failed_links,
                             orphan_files=removed, remaining=remaining)

    def clean_errors(self) -> CleanupReport:
        """Run Clean errors: failed links plus orphaned temp sidecars."""
        request = self.prepare_clean_errors()
        sweep = plan_orphan_temp_sweep(request.roots, request.protected)
        return self.apply_clean_errors(request, sweep)

    def rename_package(self, package_uid: str, name: str) -> None:
        package = self.find_package(package_uid)
        if package is None:
            return
        package.name = sanitize_filename(name, package.name)
        self.packageUpdated.emit(package.uid)
        self.save()

    def rename_link(self, uid: str, name: str) -> bool:
        """Rename a queued link before any bytes are written.

        A paused/stopped transfer may own a ``.part`` file at the old path, so
        it is deliberately not renameable; moving that partial data is a
        separate operation.  The LinkGrabber is the pre-download rename surface.
        """
        found = self._index.get(uid)
        if found is None:
            return False
        package, link = found
        if link.state not in (State.QUEUED, State.FAILED):
            self.logMessage.emit("warning", f"{link.name}: cannot rename after download started")
            return False
        if link.uid in self._jobs or link.downloaded > 0:
            self.logMessage.emit("warning", f"{link.name}: partial data is already on disk")
            return False
        old_path = link.path
        if any(path.exists() for path in
               self._temp_sidecars(old_path, link.engine)):
            self.logMessage.emit("warning",
                                 f"{link.name}: partial data is already on disk")
            return False
        updated = sanitize_filename(name, link.name)
        if not updated or updated == link.name:
            return False
        if old_path:
            self._taken_paths.discard(old_path)
        link.name = updated
        link.path = str(self._dest_for_link(package, link))
        self._taken_paths.add(link.path)
        link.error = ""
        self.linkUpdated.emit(link.uid)
        self.packageUpdated.emit(package.uid)
        self.save()
        return True

    def set_quality(self, uid: str, choice: dict | None) -> bool:
        """Choose a yt-dlp quality for a link that has not started yet.

        The pick is stored on the link, so the scheduler uses it when the link
        starts and pause/retry keep it.  Links that already own partial data
        can no longer change their stream selection.
        """
        found = self._index.get(uid)
        if found is None:
            return False
        package, link = found
        if link.engine != "ytdlp":
            return False
        if link.state not in (State.QUEUED, State.FAILED):
            self.logMessage.emit(
                "warning", f"{link.name}: cannot change quality after download started")
            return False
        if link.uid in self._jobs or link.downloaded > 0:
            self.logMessage.emit("warning",
                                 f"{link.name}: partial data is already on disk")
            return False
        old_path = link.path
        if any(path.exists() for path in
               self._temp_sidecars(old_path, link.engine)):
            self.logMessage.emit("warning",
                                 f"{link.name}: partial data is already on disk")
            return False
        if not apply_quality(link, choice):
            return False
        if old_path:
            self._taken_paths.discard(old_path)
        link.path = str(self._dest_for_link(package, link))
        self._taken_paths.add(link.path)
        link.error = ""
        self._dirty = True
        self.linkUpdated.emit(uid)
        self.packageUpdated.emit(package.uid)
        self.save()
        return True

    # ------------------------------------------------------------------ ticking
    def tick(self) -> None:
        self._drain_events()
        self._process_pending_moves()
        self._process_pending_deletions()
        if not self._closing:
            self.sync_download_dir()
            self._retry_deferred_retargets()
            self._schedule()
        now = time.monotonic()
        if self._pending_extraction and not self._closing:
            uids, self._pending_extraction = self._pending_extraction, []
            for uid in uids:
                found = self._index.get(uid)
                if found and found[1].state == State.FINISHED:
                    self._auto_extract(found[1])
        if now - self._last_stats >= 0.5:
            self._last_stats = now
            self._emit_stats()
        # Durable queue state: a short debounce after any change, a periodic
        # flush otherwise, so a crash right after adding a link keeps it.
        interval = 1.0 if self._dirty else 15.0
        if time.time() - self._last_save >= interval:
            self.save()

    def _drain_events(self, limit: int = 500) -> None:
        for _ in range(limit):
            try:
                event = self._events.get_nowait()
            except queue.Empty:
                return
            try:
                self._handle_event(event)
            except Exception:
                log.exception("event handling failed")

    def _handle_event(self, event: tuple) -> None:
        kind = event[0]
        uid = event[1]
        token = getattr(event, "job_token", None)
        if kind == "thread_end":
            if token is not None and self._job_tokens.get(uid) != token:
                return
            self._jobs.pop(uid, None)
            self._threads.pop(uid, None)
            self._job_tokens.pop(uid, None)
            if token is None or self._event_tokens.get(uid) == token:
                self._event_tokens.pop(uid, None)
            if uid in self._restart_after_job:
                self._restart_after_job.discard(uid)
                found = self._index.get(uid)
                if found and found[1].state == State.ACTIVE:
                    self._restart_finalising_link(uid)
            return
        if token is not None and token != self._event_tokens.get(uid):
            if kind == "done":
                pending = self._results.get(uid)
                if getattr(pending, "job_token", None) == token:
                    self._results.pop(uid, None)
            return
        found = self._index.get(uid)
        if not found:
            return
        package, link = found

        # A finished/extracting/challenged link is terminal for transfer
        # events. Late progress, metadata, stop or failure events must not
        # revive it or demote it while extraction or the hand-off is pending.
        if (link.state in (State.FINISHED, State.EXTRACTING, State.SKIPPED,
                           State.UNVERIFIED, State.CHALLENGE)
                and kind in ("progress", "meta", "connections", "stopped",
                             "cancelled", "failed", "failed_password",
                             "challenge", "password")):
            return

        # A link stopped by the user stays Queued without an error. Events from
        # the job that was winding down must not restart it, mark a failure or
        # open a challenge; a real completion (done) is still applied below.
        if uid in self._stopped and kind in (
                "stopped", "cancelled", "failed", "failed_password",
                "challenge", "password"):
            if link.state == State.ACTIVE:
                # Stop arrived while the last bytes were being finalised and
                # the job then aborted (or stopped) instead of completing.
                # Apply the clean Queued state now; the hold blocks a retry.
                self._set_state(uid, State.QUEUED)
            return

        if uid in self._restart_after_job and kind in (
                "stopped", "cancelled", "failed", "failed_password",
                "challenge", "password"):
            # Start was pressed while a stopped finalising job was still
            # active. If it fails or stops instead of finishing, ignore the
            # old outcome and queue a clean new attempt.
            self._restart_after_job.discard(uid)
            self._restart_finalising_link(uid)
            return

        # A queued link has no running attempt whose terminal event should
        # apply.  Untagged job events are legacy/manual input: accept them
        # only while a stopped link keeps its progress bytes, or when no
        # token-tagged attempt owns the link.
        if kind in ("failed", "failed_password", "challenge", "password"):
            if link.state == State.QUEUED:
                return
        if token is None:
            if uid in self._event_tokens:
                if not (uid in self._stopped and kind == "progress"):
                    return
            elif link.state == State.QUEUED and uid not in self._stopped:
                return

        if kind == "progress":
            if link.state not in (State.ACTIVE, State.QUEUED):
                return
            payload = event[2] if len(event) > 2 else {}
            link.downloaded = int(payload.get("downloaded") or 0)
            if payload.get("size"):
                link.size = int(payload["size"])
            if uid in self._stopped:
                # Keep the last progress bytes but do not revive a stopped link.
                link.speed = 0.0
                link.connections = 0
                self.linkUpdated.emit(uid)
                return
            link.speed = float(payload.get("speed") or 0.0)
            if link.state != State.ACTIVE:
                link.state = State.ACTIVE
            self.linkUpdated.emit(uid)
        elif kind == "meta":
            payload = event[2]
            if payload.get("size"):
                link.size = int(payload["size"])
            name = payload.get("name")
            if name and not link.name:
                link.name = name
            self.linkUpdated.emit(uid)
        elif kind == "connections":
            if uid in self._stopped or link.state not in (State.ACTIVE, State.QUEUED):
                return
            payload = event[2]
            connections = int(payload.get("connections") or 0)
            if connections != link.connections:
                link.connections = connections
                self.linkUpdated.emit(uid)
        elif kind == "log":
            payload = event[2]
            self.logMessage.emit(str(payload.get("level") or "info"),
                                 str(payload.get("message") or ""))
        elif kind == "done":
            self._restart_after_job.discard(uid)
            self._results.pop(uid, None)
            if (uid in self._settled
                    or link.state in (State.FINISHED, State.EXTRACTING,
                                       State.CHALLENGE)):
                # Keep the marker: a late done event must not make a later
                # _settle_results() re-import the same completed job, and a
                # challenged link must not be promoted to Finished.
                return
            self._on_done(package, link, event[2], event[3], event[4] if len(event) > 4 else {})
            self._settled.add(uid)
        elif kind == "stopped":
            # A pause/stop action may already have applied its state, or the
            # user may have resumed the link while the old job was winding
            # down. Never let that old job's late stopped event overwrite the
            # newer state (which would leave a resumed link stuck paused).
            if link.state != State.ACTIVE:
                return
            paused = bool(event[2]) if len(event) > 2 else False
            link.state = State.PAUSED if paused else State.QUEUED
            link.speed = 0.0
            link.connections = 0
            self.linkUpdated.emit(uid)
            self.packageUpdated.emit(package.uid)
        elif kind == "cancelled":
            link.speed = 0.0
            link.connections = 0
            self.linkUpdated.emit(uid)
        elif kind == "challenge":
            self._enter_challenge(
                package,
                link,
                str(event[2]) if len(event) > 2 else "Captcha required",
                str(event[3]) if len(event) > 3 else "",
                int(event[4]) if len(event) > 4 else 0,
                str(event[5]) if len(event) > 5 else "",
            )
        elif kind == "password":
            self._enter_password(
                package,
                link,
                str(event[2]) if len(event) > 2 else "File password required",
                str(event[3]) if len(event) > 3 else "",
            )
        elif kind == "failed_password":
            self._on_failed(package, link,
                            str(event[2]) if len(event) > 2 else "wrong password",
                            wrong_password=True)
        elif kind == "failed":
            self._on_failed(package, link, str(event[2]) if len(event) > 2 else "error")
        elif kind == "extracted":
            ok = bool(event[2])
            message = str(event[3]) if len(event) > 3 else ""
            manual = bool(event[6]) if len(event) > 6 else False
            if ok:
                if EXTRACTION_FAILED in link.comment:
                    link.comment = "  ".join(
                        part for part in link.comment.split("  ")
                        if part != EXTRACTION_FAILED)
                if "extracted" not in link.comment.split("  "):
                    link.comment = ((link.comment + "  " if link.comment else "")
                                    + "extracted")
                link.error = ""
                link.meta["extracted"] = True
                extracted = str(event[4]) if len(event) > 4 else ""
                if extracted:
                    link.path = extracted
                    self._taken_paths.add(extracted)
                    self._remember_final_payload(extracted)
                for sibling_uid in (event[5] if len(event) > 5 else ()):
                    found_sibling = self._index.get(sibling_uid)
                    if not found_sibling:
                        continue
                    sibling_package, sibling = found_sibling
                    sibling.meta["extracted"] = True
                    if extracted and sibling.path and not Path(sibling.path).exists():
                        # Its volume was deleted with the rest of the set.
                        sibling.path = extracted
                        self._taken_paths.add(extracted)
                    self.linkUpdated.emit(sibling.uid)
                    self.packageUpdated.emit(sibling_package.uid)
                self.logMessage.emit("info", f"Extracted {link.name}")
            else:
                # The download itself succeeded; keep it Finished but make the
                # extraction failure visible in the row and its tooltips.
                link.error = EXTRACTION_FAILED + (f": {message}" if message else "")
                if EXTRACTION_FAILED not in link.comment:
                    link.comment = ((link.comment + "  ") if link.comment
                                    else "") + EXTRACTION_FAILED
                self.logMessage.emit("warning", f"Extraction failed for {link.name}: {message}")
                self._report_failure(
                    message or "extraction failed", code="extraction_failed",
                    link_uid=link.uid,
                    details={"name": link.name, "path": link.path},
                )
                if self.settings.notify:
                    self.notification.emit("Extraction failed",
                                           f"{link.name}: {message}")
                    self._notified_failures.add(link.uid)
            link.state = State.FINISHED
            self.linkUpdated.emit(uid)
            self.packageUpdated.emit(package.uid)
            self.save()
            # _on_done held this notice back while extraction was owed; the
            # extraction outcome, success or failure, finally settles the queue.
            # A manual Extract now is not a queue completion: announcing it
            # again would repeat the notice the download already produced.
            if not manual:
                self._announce_completion(package)

    def _announce_completion(self, package: Package) -> None:
        """Announce a settled queue once, without repeating reported failures."""
        if not self.settings.notify or self.pending_count() != 0 or self._challenges:
            return
        problems = self._extraction_failures() + [
            link for _pkg, link in self._index.values()
            if link.state in (State.FAILED, State.OFFLINE)]
        current = {link.uid for link in problems}
        self._notified_failures &= current
        new = [link for link in problems if link.uid not in self._notified_failures]
        if new:
            if len(new) == 1:
                link = new[0]
                detail = (f"{link.name}: {link.extraction_error or 'extraction failed'}"
                          if link.extraction_failed
                          else f"{link.name}: {link.error or 'download failed'}")
            else:
                detail = f"{len(new)} downloads or archives failed"
            self.notification.emit("Downloads finished with errors", detail)
            self._notified_failures.update(current)
        elif not problems:
            # Nothing failed (or every failure was already reported): only a
            # genuinely clean queue may claim that all downloads are complete.
            self.notification.emit("Downloads finished",
                                   f"{package.name}: all downloads are complete")

    def _settle_results(self) -> None:
        """Apply completions whose done event is not (yet) in the queue."""
        for uid, job in list(self._jobs.items()):
            if uid in self._settled:
                continue
            job_token = self._job_tokens.get(uid)
            if (job_token is not None
                    and job_token != self._event_tokens.get(uid)):
                continue
            found = self._index.get(uid)
            if found and found[1].state in (State.FINISHED, State.EXTRACTING,
                                            State.CHALLENGE):
                continue
            result = getattr(job, "completed", None)
            if result is not None and uid not in self._results:
                payload = (result.path, result.size, result.meta)
                self._results[uid] = (_JobTagged(payload, job_token)
                                      if job_token is not None else payload)
        for uid, entry in list(self._results.items()):
            self._results.pop(uid, None)
            if uid in self._settled:
                continue
            token = getattr(entry, "job_token", None)
            if token is not None and token != self._event_tokens.get(uid):
                continue
            found = self._index.get(uid)
            if not found:
                continue
            package, link = found
            if link.state in (State.FINISHED, State.EXTRACTING, State.CHALLENGE):
                continue
            path, size, meta = entry
            self._settled.add(uid)
            self._on_done(package, link, path, size, meta)

    # ------------------------------------------------------------------ jobs
    def _schedule(self) -> None:
        if not self._running:
            return
        job_limit = max(1, self.settings.max_concurrent)
        if len(self._jobs) >= job_limit:
            return
        host_limit_default = max(1, self.settings.max_per_host)
        now = time.time()
        candidates = [
            (package, link) for package, link in self._index.values()
            if link.state == State.QUEUED and package.enabled
        ]
        candidates.sort(key=lambda item: (-item[1].priority, item[1].added))
        for package, link in candidates:
            if len(self._jobs) >= job_limit:
                break
            if link.uid in self._jobs:
                continue
            if link.uid in self._pending_moves:
                continue
            if link.uid in self._stopped:
                continue
            if float(link.meta.get("next_try") or 0) > now:
                continue
            host_limit = host_limit_default
            if self._hoster_key(link):
                # JDownloader's XFS plugins allow one free download per host at
                # a time; ex-load explicitly reports a limit of 1. Extra slots
                # only make the page flow fail.
                host_limit = 1
            if self._host_slots(link.host) >= host_limit:
                continue
            self._start_link(package, link)

    @staticmethod
    def _hoster_key(link: Link) -> str:
        key = link.meta.get("hoster")
        if isinstance(key, str) and key and hoster_named(key) is not None:
            return key
        plugin = hoster_for(link.url)
        return plugin.key if plugin is not None else ""

    def _host_slots(self, host: str) -> int:
        count = 0
        for uid in self._jobs:
            found = self._index.get(uid)
            if found and found[1].host == host:
                count += 1
        return count

    def _start_link(self, package: Package, link: Link) -> None:
        dest = (Path(link.path) if link.path
                else self._dest_for_link(package, link))
        if link.engine == "ytdlp" and not dest.suffix:
            # Re-check at start time: the old output may have appeared after
            # the link was queued, and another link may hold this stem.
            previous = str(dest)
            dest = unique_media_path(dest, self._taken_paths, ignore=previous)
            self._taken_paths.discard(previous)
            self._taken_paths.add(str(dest))
            link.path = str(dest)
        link.path = str(dest)
        try:
            existing = dest.stat().st_size if dest.exists() else 0
        except OSError:
            existing = 0
        if existing > 0 and link.size and existing == link.size:
            if link.meta.get("verify"):
                # Kept until the job finishes so pause/retry also verify.
                log.info("downloading %s again to verify its existing file", link.name)
            else:
                # A same-size file is not proof of the requested content: say
                # so explicitly instead of reporting it as already downloaded.
                link.state = State.UNVERIFIED
                link.downloaded = existing
                link.finished = time.time()
                link.error = ""
                self.linkUpdated.emit(link.uid)
                self.packageUpdated.emit(package.uid)
                self.logMessage.emit(
                    "warning",
                    f"{link.name} already exists; its content was not verified",
                )
                return
        hoster_key = self._hoster_key(link)
        account = self.accounts.for_host(link.host) or self.accounts.for_host(link.url)
        headers: dict[str, str] = {}
        referer = link.meta.get("referer")
        if referer:
            headers["Referer"] = referer
        cookie_entries = self._link_cookies.get(link.uid, [])
        quality = link.meta.get("quality")
        if not isinstance(quality, dict):
            quality = {}
        headers.update(auth_headers_for(account))
        if self.settings.user_agent:
            headers["User-Agent"] = self.settings.user_agent
        # LinkCrawler rule headers travel with the grabbed link and are
        # authoritative: a rule may deliberately override a default header.
        custom = link.meta.get("headers")
        if isinstance(custom, dict):
            for name, value in custom.items():
                if isinstance(name, str) and isinstance(value, str) and name and value:
                    headers[name] = value
        options = JobOptions(
            dest=dest,
            # XFileSharingPro free downloads are a single connection.
            chunks=1 if hoster_key else self.settings.chunks_per_file,
            retries=self.settings.retries,
            timeout=self.settings.timeout,
            proxy=self.settings.proxy,
            headers=headers,
            user_agent=self.settings.user_agent,
            speed_limit=self.settings.speed_limit_bytes,
            ytdlp_path=self.settings.ytdlp_path,
            cookies_browser=self.settings.ytdlp_cookies_browser,
            cookie_entries=cookie_entries,
            reserved_paths=frozenset(self._taken_paths),
            username=account.username if account else "",
            password=account.password if account else "",
            link_password=self._link_passwords.get(link.uid, ""),
            captcha_token=self._link_captcha_tokens.get(link.uid, ""),
            format_selector=str(quality.get("format") or ""),
            container=str(quality.get("container") or ""),
            hoster=hoster_key,
        )
        token = self._next_job_token()
        emit = self._make_emitter(link.uid, token)
        job: JobBase
        if link.engine == "ytdlp":
            job = YtdlpJob(link.url, options, emit=emit, expected_size=link.size,
                           known_name=link.name, media=link.meta.get("media"))
        else:
            job_cookies = self.cookies
            if cookie_entries:
                job_cookies = CookieStore()
                job_cookies.import_entries(self.cookies.export())
                job_cookies.import_entries(cookie_entries)
            job = HttpJob(link.url, options, limiter=self.limiter, cookies=job_cookies,
                          emit=emit, known_name=link.name)
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            link.state = State.FAILED
            link.error = f"cannot create folder: {exc}"
            self._report_failure(
                link.error, code="folder_error", link_uid=link.uid,
                details={"name": link.name, "path": str(dest), "url": link.url},
            )
            self.linkUpdated.emit(link.uid)
            return
        link.state = State.ACTIVE
        link.error = ""
        link.speed = 0.0
        link.connections = 0
        self._job_tokens[link.uid] = token
        self._event_tokens[link.uid] = token
        self._jobs[link.uid] = job
        thread = threading.Thread(target=self._run_job,
                                  args=(link, job, token),
                                  name=f"job-{link.uid}", daemon=True)
        self._threads[link.uid] = thread
        thread.start()
        self.linkUpdated.emit(link.uid)
        self.packageUpdated.emit(package.uid)
        log.info("started %s (%s)", link.name, link.host)
        self.logMessage.emit("info", f"Downloading {link.name} ({link.host})")

    def _make_emitter(self, uid: str, token: int):
        def emit(kind: str, **payload) -> None:
            self._events.put(_JobTagged((kind, uid, payload), token))
        return emit

    def _run_job(self, link: Link, job: JobBase, token: int) -> None:
        def post(*fields) -> None:
            self._events.put(_JobTagged(fields, token))

        try:
            result: Result = job.run()
        except JobStopped as exc:
            post("stopped", link.uid, exc.paused)
        except JobCancelled:
            post("cancelled", link.uid)
        except JobChallenge as exc:
            # Not a retryable failure: park it for the browser hand-off.
            post("challenge", link.uid, exc.reason, exc.provider,
                 exc.status, exc.url)
        except JobPassword as exc:
            # Same: ask for the file password in the hand-off queue.
            post("password", link.uid, exc.reason, exc.url)
        except JobPasswordRejected as exc:
            # A rejected password is final; the manager clears it and retries
            # only after the user starts the link again.
            post("failed_password", link.uid, str(exc))
        except JobError as exc:
            post("failed", link.uid, str(exc))
        except Exception as exc:  # pragma: no cover - defensive
            log.exception("job crashed for %s", link.url)
            post("failed", link.uid, f"unexpected error: {exc}")
        else:
            # Record it before the event: a pause in this window must settle
            # as Finished instead of pausing a download that already has output.
            self._results[link.uid] = _JobTagged(
                (result.path, result.size, result.meta), token)
            post("done", link.uid, result.path, result.size, result.meta)
        finally:
            post("thread_end", link.uid)

    def _on_done(self, package: Package, link: Link, path: str, size: int,
                 meta: dict) -> None:
        self._restart_after_job.discard(link.uid)
        self._release_stopped(link)
        link.meta.pop("verify", None)
        link.state = State.FINISHED
        previous_path = link.path
        if path:
            # A yt-dlp page link starts life as "watch" and finishes as
            # "watch.mp4"; move the filename reservation and show the real
            # name instead of keeping the extensionless placeholder.
            if previous_path and previous_path != path:
                self._taken_paths.discard(previous_path)
            self._taken_paths.add(path)
            planned = Path(link.name).suffix.lower()
            produced = Path(path).suffix.lower()
            if Path(path).suffix and (not planned or planned != produced):
                # yt-dlp changed the extension: a page link got its real
                # container, or the MP4 merge fell back to MKV.
                link.name = Path(path).name
                quality = link.meta.get("quality")
                if isinstance(quality, dict) and produced:
                    quality["ext"] = produced.lstrip(".")
                    label = str(quality.get("label") or "")
                    head = label.rsplit(" · ", 1)[0] if " · " in label else label
                    if head:
                        quality["label"] = f"{head} · {produced.lstrip('.')}"
        link.path = path
        if path:
            self._remember_final_payload(path)
        # A finished download owns no temporary data. Clean leftovers from the
        # planned and final names, including a stale .part.json.tmp left by an
        # interrupted metadata write. Never touch another link's final or temp
        # file whose name resembles a yt-dlp format stream.
        own_paths = {candidate for candidate in (previous_path, path) if candidate}
        protected = self._protected_paths(own_paths, link.uid)
        for candidate in own_paths:
            for artifact in self._temp_sidecars(candidate, link.engine):
                if str(artifact) not in protected:
                    _remove_temp_path(artifact)
        # The session cookie was only needed while running the job. Drop it on
        # success so finished links do not retain scraping credentials; a
        # failed link keeps it for an explicit retry.
        self._link_cookies.pop(link.uid, None)
        self._link_passwords.pop(link.uid, None)
        self._link_captcha_tokens.pop(link.uid, None)
        link.downloaded = int(size or 0)
        link.size = max(int(size or 0), link.size or 0)
        link.finished = time.time()
        link.speed = 0.0
        link.connections = 0
        link.error = ""
        link.meta.pop("attempts", None)
        link.meta.pop("next_try", None)
        link.meta.pop("auto_retry", None)
        self._error_streak = 0
        self.stats.add_file(link.host, int(size or 0))
        log.info("finished %s (%s)", link.name, link.path)
        self.linkUpdated.emit(link.uid)
        self.packageUpdated.emit(package.uid)
        self.save()

        # A multi-volume set extracts once, when its last volume arrives; until
        # then the completion is owed an extraction and must not report itself
        # as the end of the queue.
        owed = False
        if self.settings.auto_extract and (is_archive(Path(path))
                                           or volume_key(Path(path)) is not None):
            owed = self._auto_extract(link)
        if not owed:
            self._announce_completion(package)

    def _report_failure(self, message: str, *, code: str, link_uid: str = "",
                        plugin: str = "", details: dict | None = None) -> None:
        """Record a terminal failure in the structured agent log, if enabled."""
        if self.agent_log is None:
            return
        try:
            if plugin:
                self.agent_log.report_plugin_failure(
                    plugin, message, code=code, details=details,
                    link_uid=link_uid)
            else:
                self.agent_log.report(
                    message, level="error", origin="app", code=code,
                    details=details, link_uid=link_uid)
        except Exception:
            log.warning("could not record a failure in the agent log",
                        exc_info=True)

    def _on_failed(self, package: Package, link: Link, message: str, *,
                   wrong_password: bool = False) -> None:
        # Never clean temp data here: a failed job may resume from it, and the
        # download stays in the list until the user removes it manually.
        attempts = int(link.meta.get("attempts") or 0) + 1
        link.meta["attempts"] = attempts
        link.error = message
        link.speed = 0.0
        link.connections = 0
        if wrong_password:
            # A retry with the same rejected password cannot succeed.  Drop it
            # so a later Start asks for the password again.
            self._link_passwords.pop(link.uid, None)
        # Widget tokens are one-use; a failed attempt must park the link again
        # instead of repeating a stale response.
        self._link_captcha_tokens.pop(link.uid, None)
        hard_stop = any(marker in message for marker in _FATAL_ERROR_MARKERS)
        permanent = wrong_password or hard_stop or any(
            marker in message for marker in _PERMANENT_ERROR_MARKERS)
        auto_retry = bool(self.settings.auto_retry_failed) and not hard_stop
        if auto_retry:
            link.meta["auto_retry"] = True
        else:
            link.meta.pop("auto_retry", None)
        if auto_retry or (attempts <= FILE_RETRIES and not permanent):
            delay = min(300, 5 * attempts) if auto_retry else 5 * attempts
            link.meta["next_try"] = time.time() + delay
            link.state = State.QUEUED
            self.logMessage.emit("warning", f"{link.name}: {message} (retrying in {delay}s)")
        else:
            self._finalise_failure(link, message, wrong_password=wrong_password)
        self.linkUpdated.emit(link.uid)
        self.packageUpdated.emit(package.uid)
        self.save()

    def _finalise_failure(self, link: Link, message: str, *,
                          wrong_password: bool = False) -> None:
        link.state = State.FAILED
        self.stats.add_failure()
        self._error_streak += 1
        self.logMessage.emit("error", f"{link.name}: {message}")
        self._report_failure(
            message, code="download_failed", link_uid=link.uid,
            plugin=self._hoster_key(link),
            details={
                "name": link.name, "url": link.url, "host": link.host,
                "engine": link.engine,
                "attempts": int(link.meta.get("attempts") or 0),
                "wrong_password": bool(wrong_password),
            },
        )
        if self.settings.notify:
            self.notification.emit("Download failed", f"{link.name}: {message}")
            self._notified_failures.add(link.uid)
        self._maybe_reconnect()

    # ------------------------------------------------------------------ extraction
    #: Comment marker for a finished first volume whose set is still arriving.
    SET_WAIT = "waiting for the other volumes"

    def _extraction_target(self, link: Link) -> Path:
        """Folder the link's archive extracts into."""
        path = Path(link.path)
        # The requested name names the set; a destination renamed by a
        # collision must still extract into the set's own folder.
        name = set_name(link.name) if link.name and volume_key(link.name) else ""
        base = (Path(self.settings.extract_target_dir.strip()).expanduser()
                if self.settings.extract_target_dir.strip() else path.parent)
        if not self.settings.extract_subfolder:
            return base
        return base / (name or set_name(path))

    @staticmethod
    def _target_occupied(target: Path) -> bool:
        """True when extracting into ``target`` would hit an existing path.

        A broken symlink does not satisfy ``exists()`` but still makes the
        target folder impossible to create, so it counts as occupied too.
        """
        try:
            if target.exists():
                return not target.is_dir() or any(target.iterdir())
            return target.is_symlink()
        except OSError:
            return True

    @staticmethod
    def _volume_name(link: Link) -> str:
        """Name that identifies the link's set, even after a renamed download.

        ``link.name`` is what was requested (``show.part2.rar``); a destination
        that had to become ``show.part2 (1).rar`` must not split the set.
        """
        if link.name and volume_key(link.name) is not None:
            return link.name
        return Path(link.path).name if link.path else ""

    def _members_with(self, key: tuple[str, str], parent: Path) -> list[Link]:
        """Queued links in ``parent`` that belong to the set ``key``."""
        return [link for _package, link in self.iter_links()
                if link.path and Path(link.path).parent == parent
                and volume_key(self._volume_name(link)) == key]

    def _set_members(self, link: Link) -> list[Link]:
        """Queued links in the same folder that belong to ``link``'s set."""
        key = volume_key(self._volume_name(link))
        if key is None or not link.path:
            return []
        return self._members_with(key, Path(link.path).parent)

    def _set_primary(self, members: list[Link]) -> Link | None:
        """The queued link holding the set's first volume."""
        for member in members:
            if member.path and is_first_volume(Path(self._volume_name(member))):
                return member
        return None

    def _set_wait_note(self, link: Link, note: str) -> bool:
        """Set or clear the set-waiting note in ``link``'s comment."""
        parts = [part for part in link.comment.split("  ")
                 if part and not part.startswith(self.SET_WAIT)]
        if note:
            parts.append(note)
        updated = "  ".join(parts)
        if updated == link.comment:
            return False
        link.comment = updated
        return True

    def _auto_extract(self, link: Link) -> bool:
        """Extract a finished archive, or wait for its whole set to arrive.

        Returns True while extraction is still owed for this completion, so a
        half-arrived set never announces the queue as finished.
        """
        path = Path(link.path)
        if volume_key(self._volume_name(link)) is None:
            # Not a volume of any set: a plain archive extracts right away.
            if is_archive(path):
                self._start_extraction(link)
                return True
            return False
        members = self._set_members(link)
        primary = self._set_primary(members)
        if primary is None or primary.meta.get("extracted") is not None:
            # No first volume in the queue, or this set already extracted.
            return False
        if primary.state == State.EXTRACTING:
            return True
        if primary.state != State.FINISHED:
            # The first volume itself is still on its way; its own completion
            # re-evaluates the set.
            return primary.is_pending()
        waiting = [member for member in members if member.is_pending()]
        if waiting:
            parts = f"{len(waiting)} part{'s' if len(waiting) > 1 else ''}"
            note = f"{self.SET_WAIT} ({parts} not finished yet)"
            if self._set_wait_note(primary, note):
                self.linkUpdated.emit(primary.uid)
                self.logMessage.emit(
                    "info",
                    f"{primary.display_name}: extraction waits for {parts} "
                    f"not finished yet",
                )
            return True
        # Every volume of the set is on disk: extract it once, from volume 1.
        self._set_wait_note(primary, "")
        self._start_extraction(primary)
        return True

    def _recheck_sets(self, identities: list[tuple[Path, tuple[str, str]]]) -> None:
        """Re-evaluate sets whose members were removed from the queue."""
        if not self.settings.auto_extract:
            return
        for parent, key in identities:
            primary = self._set_primary(self._members_with(key, parent))
            if primary is not None and primary.state == State.FINISHED:
                self._auto_extract(primary)

    @staticmethod
    def _extraction_ready(link: Link) -> bool:
        """A finished download or an archive imported from local disk."""
        return (link.state == State.FINISHED
                or (link.engine == "file" and link.state == State.SKIPPED))

    def can_extract_now(self, uid: str) -> bool:
        """True when ``uid`` is a finished or local archive ready to extract.

        A local archive imported into Downloads is stored as ``SKIPPED``
        because its file is already on disk; it is just as extractable as a
        finished download.  Every queued multi-volume part must be ready and on
        disk, and the set's first volume must be among them, so extraction
        always starts from volume 1.  In subfolder mode a pre-existing
        non-empty target is also a collision, so the action is withheld before
        the user can click it.  The row menu and :meth:`extract_now` share this
        predicate, so a disabled entry never hides a working path.
        """
        found = self._index.get(uid)
        if found is None:
            return False
        _package, link = found
        if not self._extraction_ready(link) or not link.path:
            return False
        path = Path(link.path)
        if not path.is_file() or not (is_archive(path)
                                      or volume_key(path) is not None):
            return False
        members = self._set_members(link)
        if any(not self._extraction_ready(member) or not member.path
               or not Path(member.path).is_file() for member in members):
            return False
        if members and self._set_primary(members) is None:
            # A set without its first volume cannot extract from volume 1.
            return False
        # A set extracts as one unit.  An older build may have marked only its
        # first volume, so any marked member with an existing output makes the
        # whole set ineligible instead of starting a doomed second run.
        extracted = any(member.meta.get("extracted") for member in members)
        # Subfolder mode knows the exact output folder before extraction, so
        # any occupied target is a collision and must not offer the action.
        # Source-folder mode keeps its original marker-only policy because its
        # target is the download folder, whose existing contents are normal;
        # its collision check stays at extraction time.
        target = self._extraction_target(link)
        if self.settings.extract_subfolder:
            if self._target_occupied(target):
                return False
        elif extracted or link.meta.get("extracted"):
            try:
                if target.exists() and (not target.is_dir()
                                        or any(target.iterdir())):
                    return False
            except OSError:
                return False
        return True

    def extract_now(self, uids: list[str]) -> int:
        """Extract every eligible archive among ``uids`` now.

        The configured extraction folder, ordered password list,
        delete-after-extract option and the collision/traversal checks in
        :func:`jdlite.archive.extract_archive` all apply, so this is the same
        path as automatic extraction.  A multi-volume set extracts once from
        its first volume, and only when every queued part is ready on disk and
        that first volume is present.  Returns how many archives or sets were
        started.
        """
        started = 0
        planned: set[str] = set()
        for uid in uids:
            found = self._index.get(uid)
            if found is None:
                continue
            _package, link = found
            if link.state == State.EXTRACTING:
                self.logMessage.emit("info", f"{link.name}: extraction is already running")
                continue
            if not self.can_extract_now(uid):
                if link.meta.get("extracted"):
                    self.logMessage.emit("info", f"{link.name}: already extracted")
                elif not any(member.state == State.EXTRACTING
                             for member in self._set_members(link)):
                    self.logMessage.emit(
                        "warning",
                        f"{link.name}: only a finished or local archive with "
                        "all parts on disk can be extracted now",
                    )
                continue
            # A set extracts once from volume 1, exactly as automatic
            # extraction does; a single archive extracts itself.  The
            # availability check already proved every member is on disk.
            primary = self._set_primary(self._set_members(link)) or link
            if primary.uid in planned:
                continue
            planned.add(primary.uid)
            self._start_extraction(primary, manual=True)
            self.logMessage.emit("info", f"Extracting {primary.display_name} now")
            started += 1
        return started

    def _start_extraction(self, link: Link, *, manual: bool = False) -> None:
        path = Path(link.path)
        link.state = State.EXTRACTING
        self._dirty = True
        self.save()  # a crash during extraction must be recoverable
        self._set_wait_note(link, "")
        self.linkUpdated.emit(link.uid)

        target = self._extraction_target(link)
        # Deleting "the archive" of a set means every volume of it, and the
        # sibling rows must follow the payload instead of a vanished file.
        members = self._set_members(link)
        volumes = [Path(member.path) for member in members if member.path] or [path]
        siblings = tuple(member.uid for member in members if member.uid != link.uid)

        def work() -> None:
            ok = False
            message = ""
            extracted = ""
            # Every volume of a successfully extracted set shares that state,
            # so no sibling row offers a second run; only the volumes actually
            # deleted by delete-after-extract move their row to the output.
            extracted_siblings: tuple[str, ...] = ()
            try:
                ok, message = extract_archive(
                    path,
                    subfolder=self.settings.extract_subfolder,
                    target_name=target.name,
                    target_dir=(self.settings.extract_target_dir.strip() or None),
                    passwords=self.settings.extract_passwords,
                    log_line=lambda text: self.logMessage.emit("info", f"extract: {text}"),
                )
                delete_attempted = False
                if ok and self.settings.extract_delete_archive:
                    delete_attempted = True
                    for volume in volumes:
                        try:
                            volume.unlink(missing_ok=True)
                        except OSError:
                            continue
                if ok:
                    extracted_siblings = siblings
                # A deleted archive must not look like a missing download on the
                # next start; point the link at what extraction produced instead.
                if ok and delete_attempted and target.is_dir():
                    extracted = str(target)
            except Exception as exc:  # pragma: no cover - defensive boundary
                # A backend or filesystem surprise must settle the link, not
                # leave it extracting forever and block the queue.
                log.exception("extraction crashed for %s", path)
                message = f"unexpected extraction error: {exc}"
            self._events.put(("extracted", link.uid, ok, message, extracted,
                              extracted_siblings, manual))

        thread = threading.Thread(target=work, name=f"extract-{link.uid}", daemon=True)
        self._archive_pool = [item for item in self._archive_pool if item.is_alive()]
        self._archive_pool.append(thread)
        thread.start()

    # ------------------------------------------------------------------ reconnect
    def _maybe_reconnect(self) -> None:
        threshold = self.settings.reconnect_after_errors
        script = self.settings.reconnect_script
        if not threshold or not script or self._error_streak < threshold:
            return
        self._error_streak = 0
        self.logMessage.emit("info", "Running reconnect script")
        from .scheduler import run_script

        def work() -> None:
            ok, message = run_script(script)
            level = "info" if ok else "warning"
            self.logMessage.emit(level, f"Reconnect: {'ok' if ok else 'failed'} {message}".strip())

        threading.Thread(target=work, daemon=True, name="reconnect").start()

    # ------------------------------------------------------------------ stats
    def _emit_stats(self) -> None:
        active = [link for _package, link in self._index.values() if link.state == State.ACTIVE]
        speed = sum(link.speed for link in active)
        pending = [link for _package, link in self._index.values() if link.is_pending()]
        remaining = sum(link.remaining or 0 for link in pending)
        payload = {
            "speed": speed,
            "active": len(active),
            "pending": len(pending),
            "waiting": max(0, len(pending) - len(active)),
            "remaining": remaining,
            "connections": sum(link.connections for link in active),
            "challenges": len(self._challenges),
            "running": self._running,
        }
        self.stats.record(speed)
        self.statsChanged.emit(payload)

    # ------------------------------------------------------------------ speed limit
    def apply_speed_limit(self) -> None:
        self.limiter.set_rate(self.settings.speed_limit_bytes)
        state = "enabled" if self.settings.speed_limit_bytes else "disabled"
        self.logMessage.emit("info", f"Speed limit {state}")

    # ------------------------------------------------------------------ shutdown
    def shutdown(self) -> None:
        self._closing = True
        self._restart_after_job.clear()
        self._timer.stop()
        for job in list(self._jobs.values()):
            job.request_stop(pause=True)
        deadline = time.monotonic() + 5
        for thread in list(self._threads.values()):
            remaining = max(0.1, deadline - time.monotonic())
            thread.join(timeout=remaining)
        for thread in list(self._archive_pool):
            remaining = max(0.1, deadline - time.monotonic())
            thread.join(timeout=min(remaining, 2.0))
        self._drain_events()  # keep a finished extraction's result
        # Finish deferred location moves now that every job thread has ended.
        self._process_pending_moves()
        self.save()


__all__ = ["DownloadManager", "State", "FILE_RETRIES", "ACCOUNTS_FILE"]
