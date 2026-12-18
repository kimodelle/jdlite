"""The download queue: scheduling, job lifecycle, retries and persistence."""
from __future__ import annotations

import logging
import queue
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from PyQt6.QtCore import QObject, QTimer, pyqtSignal

from .accounts import AccountStore, auth_headers_for
from .archive import (extract_archive, is_archive, is_first_volume, set_name,
                     volume_key)
from .captcha import merge_entries, parse_session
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
from .ytdlp_artifacts import download_artifacts

log = logging.getLogger(__name__)

FILE_RETRIES = 2  # retries of a whole link, on top of per-connection retries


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
                 stats: StatsTracker, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.settings = settings
        self.accounts = accounts
        self.stats = stats

        self.packages: list[Package] = []
        self._index: dict[str, tuple[Package, Link]] = {}
        self._jobs: dict[str, JobBase] = {}
        self._threads: dict[str, threading.Thread] = {}
        self._events: queue.Queue = queue.Queue()
        self._results: dict[str, tuple[str, int, dict]] = {}
        self._settled: set[str] = set()
        self._running = True
        self._taken_paths: set[str] = set()
        # Cookies learned while scraping are session data, not queue state:
        # keep them in memory so downloads.json never stores a login cookie.
        self._link_cookies: dict[str, list[dict]] = {}
        #: File passwords entered through the hand-off queue.  Memory only:
        #: downloads.json must never contain a password.
        self._link_passwords: dict[str, str] = {}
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

        self._timer = QTimer(self)
        self._timer.setInterval(250)
        self._timer.timeout.connect(self.tick)
        self._timer.start()

        self.load()

    # ------------------------------------------------------------------ setup
    def _store_path(self) -> Path:
        return config_dir() / DOWNLOADS_FILE

    def load(self) -> None:
        data = read_json(self._store_path(), {})
        packages: list[Package] = []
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

    def save(self) -> None:
        payload = {"version": 1, "saved": time.time(),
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

    def active_count(self) -> int:
        return sum(1 for _pkg, link in self._index.values() if link.state == State.ACTIVE)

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
        """Import a pasted browser session for a challenged link and resume it.

        Returns an empty string on success, or a user-facing reason why the
        session could not be used.  The cookies stay in memory for this link
        and are never written to ``downloads.json``.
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
        entries, error = parse_session(session, entry.url or link.url)
        if error:
            return error
        self._link_cookies[uid] = merge_entries(
            self._link_cookies.get(uid, []), entries)
        self._challenges.pop(uid, None)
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
            "info",
            f"{link.name}: imported {len(entries)} session cookie(s); resuming",
        )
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

    def _dest_for(self, package: Package, name: str, engine: str = "") -> Path:
        base = Path(self.settings.download_dir).expanduser()
        folder = self._normalise_folder(package.folder) or (
            sanitize_filename(package.name, "package") if self.settings.folder_per_package else ""
        )
        if folder:
            chosen = Path(folder).expanduser()
            # An explicit per-package folder may be absolute; a relative one is
            # still rooted in the configured download directory.
            target = chosen if chosen.is_absolute() else base / chosen
        else:
            target = base
        candidate = target / sanitize_filename(name, "download")
        if engine == "ytdlp":
            return unique_media_path(candidate, self._taken_paths)
        return unique_path(candidate, self._taken_paths)

    @staticmethod
    def _partial_sidecars(path: str, engine: str) -> list[Path]:
        """Partial/state files that belong to a download destination."""
        return download_artifacts(path, engine)

    # ------------------------------------------------------------------ control
    def start_all(self) -> None:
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
        self._running = False
        self._dirty = True
        for uid, job in list(self._jobs.items()):
            found = self._index.get(uid)
            if found and found[1].state in self.NON_PAUSABLE_STATES:
                continue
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
        self._running = False
        self._dirty = True
        for uid, job in list(self._jobs.items()):
            found = self._index.get(uid)
            if found and found[1].state in self.NON_PAUSABLE_STATES:
                continue
            if self._is_finalising(job):
                job.request_stop(pause=False)
                continue
            job.request_stop(pause=False)
            self._settle_results()
            found = self._index.get(uid)
            if found and found[1].state in self.NON_PAUSABLE_STATES:
                continue
            self._set_state(uid, State.QUEUED)
        self._settle_results()
        self.logMessage.emit("info", "Downloads stopped")

    def start_links(self, uids: list[str]) -> None:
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

    def pause_links(self, uids: list[str]) -> None:
        # Apply a completion that is already queued: a pause at the completion
        # boundary must settle as Finished, not overwrite it with Paused.
        self._drain_events(10000)
        self._settle_results()
        for uid in uids:
            found = self._index.get(uid)
            if found and found[1].state in self.NON_PAUSABLE_STATES:
                continue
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
        for uid in uids:
            found = self._index.get(uid)
            if found and found[1].state in self.NON_PAUSABLE_STATES:
                continue
            job = self._jobs.get(uid)
            if job:
                if self._is_finalising(job):
                    job.request_stop(pause=False)
                    continue
                job.request_stop(pause=False)
                self._settle_results()
            found = self._index.get(uid)
            if found and found[1].state in self.NON_PAUSABLE_STATES:
                continue
            self._set_state(uid, State.QUEUED)
        self._settle_results()

    def force_start(self, uids: list[str]) -> None:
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
        states = (State.PAUSED, State.FAILED, State.OFFLINE, State.UNVERIFIED)
        if allow_queued:
            states += (State.QUEUED,)
        if link.state not in states:
            return False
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
        removed_packages: set[str] = set()
        challenge_removed = False
        affected_sets: list[tuple[Path, tuple[str, str]]] = []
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
            challenge_removed = (self._challenges.pop(uid, None) is not None
                                 or challenge_removed)
            job = self._jobs.pop(uid, None)
            if job is not None:
                job.request_cancel()
                thread = self._threads.get(uid)
                if thread is not None:
                    thread.join(timeout=2.0)
                self._threads.pop(uid, None)
            if delete_files:
                targets = [link.path] if link.path else []
                targets += [str(path) for path in
                            self._partial_sidecars(link.path, link.engine)]
                for path in targets:
                    if path:
                        try:
                            Path(path).unlink(missing_ok=True)
                        except OSError:
                            pass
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
        uids = [link.uid for _package, link in self._index.values()
                if link.state in (State.FINISHED, State.SKIPPED, State.UNVERIFIED,
                                  State.FAILED, State.OFFLINE)]
        self.remove_links(uids, delete_files=False)
        return len(uids)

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
               self._partial_sidecars(old_path, link.engine)):
            self.logMessage.emit("warning",
                                 f"{link.name}: partial data is already on disk")
            return False
        updated = sanitize_filename(name, link.name)
        if not updated or updated == link.name:
            return False
        if old_path:
            self._taken_paths.discard(old_path)
        link.name = updated
        link.path = str(self._dest_for(package, updated, link.engine))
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
               self._partial_sidecars(old_path, link.engine)):
            self.logMessage.emit("warning",
                                 f"{link.name}: partial data is already on disk")
            return False
        if not apply_quality(link, choice):
            return False
        if old_path:
            self._taken_paths.discard(old_path)
        link.path = str(self._dest_for(package, link.name, link.engine))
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
        if not self._closing:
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
        found = self._index.get(uid)
        if kind == "thread_end":
            self._jobs.pop(uid, None)
            self._threads.pop(uid, None)
            return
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

        if kind == "progress":
            if link.state not in (State.ACTIVE, State.QUEUED):
                return
            payload = event[2] if len(event) > 2 else {}
            link.downloaded = int(payload.get("downloaded") or 0)
            if payload.get("size"):
                link.size = int(payload["size"])
            link.speed = float(payload.get("speed") or 0.0)
            link.connections = int(payload.get("connections") or link.connections)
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
            payload = event[2]
            link.connections = int(payload.get("connections") or 0)
        elif kind == "log":
            payload = event[2]
            self.logMessage.emit(str(payload.get("level") or "info"),
                                 str(payload.get("message") or ""))
        elif kind == "done":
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
            found = self._index.get(uid)
            if found and found[1].state in (State.FINISHED, State.EXTRACTING,
                                            State.CHALLENGE):
                continue
            result = getattr(job, "completed", None)
            if result is not None and uid not in self._results:
                self._results[uid] = (result.path, result.size, result.meta)
        for uid, (path, size, meta) in list(self._results.items()):
            self._results.pop(uid, None)
            if uid in self._settled:
                continue
            found = self._index.get(uid)
            if not found:
                continue
            package, link = found
            if link.state in (State.FINISHED, State.EXTRACTING, State.CHALLENGE):
                continue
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
                else self._dest_for(package, link.name, link.engine))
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
            reserved_paths=self._taken_paths,
            username=account.username if account else "",
            password=account.password if account else "",
            link_password=self._link_passwords.get(link.uid, ""),
            format_selector=str(quality.get("format") or ""),
            container=str(quality.get("container") or ""),
            hoster=hoster_key,
        )
        emit = self._make_emitter(link.uid)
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
            self.linkUpdated.emit(link.uid)
            return
        link.state = State.ACTIVE
        link.error = ""
        link.speed = 0.0
        link.connections = 0
        self._jobs[link.uid] = job
        thread = threading.Thread(target=self._run_job, args=(link, job),
                                  name=f"job-{link.uid}", daemon=True)
        self._threads[link.uid] = thread
        thread.start()
        self.linkUpdated.emit(link.uid)
        self.packageUpdated.emit(package.uid)
        log.info("started %s (%s)", link.name, link.host)
        self.logMessage.emit("info", f"Downloading {link.name} ({link.host})")

    def _make_emitter(self, uid: str):
        def emit(kind: str, **payload) -> None:
            self._events.put((kind, uid, payload))
        return emit

    def _run_job(self, link: Link, job: JobBase) -> None:
        try:
            result: Result = job.run()
        except JobStopped as exc:
            self._events.put(("stopped", link.uid, exc.paused))
        except JobCancelled:
            self._events.put(("cancelled", link.uid))
        except JobChallenge as exc:
            # Not a retryable failure: park it for the browser hand-off.
            self._events.put(("challenge", link.uid, exc.reason, exc.provider,
                              exc.status, exc.url))
        except JobPassword as exc:
            # Same: ask for the file password in the hand-off queue.
            self._events.put(("password", link.uid, exc.reason, exc.url))
        except JobPasswordRejected as exc:
            # A rejected password is final; the manager clears it and retries
            # only after the user starts the link again.
            self._events.put(("failed_password", link.uid, str(exc)))
        except JobError as exc:
            self._events.put(("failed", link.uid, str(exc)))
        except Exception as exc:  # pragma: no cover - defensive
            log.exception("job crashed for %s", link.url)
            self._events.put(("failed", link.uid, f"unexpected error: {exc}"))
        else:
            # Record it before the event: a pause in this window must settle
            # as Finished instead of pausing a download that already has output.
            self._results[link.uid] = (result.path, result.size, result.meta)
            self._events.put(("done", link.uid, result.path, result.size, result.meta))
        finally:
            self._events.put(("thread_end", link.uid))

    def _on_done(self, package: Package, link: Link, path: str, size: int,
                 meta: dict) -> None:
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
        # The session cookie was only needed while running the job. Drop it on
        # success so finished links do not retain scraping credentials; a
        # failed link keeps it for an explicit retry.
        self._link_cookies.pop(link.uid, None)
        self._link_passwords.pop(link.uid, None)
        link.downloaded = int(size or 0)
        link.size = max(int(size or 0), link.size or 0)
        link.finished = time.time()
        link.speed = 0.0
        link.connections = 0
        link.error = ""
        link.meta.pop("attempts", None)
        link.meta.pop("next_try", None)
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
        permanent = wrong_password or any(marker in message for marker in
                        ("HTTP 404", "HTTP 410", "HTTP 403", "HTTP 401", "not available",
                         "yt-dlp: ERROR: Unsupported URL", "not installed"))
        if attempts <= FILE_RETRIES and not permanent:
            delay = 5 * attempts
            link.meta["next_try"] = time.time() + delay
            link.state = State.QUEUED
            self.logMessage.emit("warning", f"{link.name}: {message} (retrying in {delay}s)")
        else:
            link.state = State.FAILED
            self.stats.add_failure()
            self._error_streak += 1
            self.logMessage.emit("error", f"{link.name}: {message}")
            if self.settings.notify:
                self.notification.emit("Download failed", f"{link.name}: {message}")
                self._notified_failures.add(link.uid)
            self._maybe_reconnect()
        self.linkUpdated.emit(link.uid)
        self.packageUpdated.emit(package.uid)
        self.save()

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
        self.save()


__all__ = ["DownloadManager", "State", "FILE_RETRIES", "ACCOUNTS_FILE"]
