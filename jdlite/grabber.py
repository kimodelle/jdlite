"""LinkGrabber: holds analysed candidates until the user moves them over."""
from __future__ import annotations

import fcntl
import logging
import queue
import shutil
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from PyQt6.QtCore import QObject, QTimer, pyqtSignal

from .accounts import AccountStore
from .agent_log import AgentLog
from .config import Settings
from .destinations import (effective_folder as effective_destination,
                           normalise_folder)
from .extractor import Analyzer, Candidate
from .models import apply_quality, new_uid
from .net import sanitize_filename, ts_source_output_name
from .plugins import host_label, package_name_for_url
from .store import read_json, write_json

log = logging.getLogger(__name__)

GRABBER_VERSION = 1
SAVE_DELAY_MS = 600
MAX_PACKAGES = 2000
MAX_LINKS = 50000
_SECRET_META_KEYS = {"cookie", "cookies"}
_SECRET_HEADER_NAMES = {"cookie", "cookie2", "set-cookie"}


def _text(value: Any, default: str = "") -> str:
    """Return a persisted string, or *default* for a non-string value."""
    return value if isinstance(value, str) else default


def _persisted_meta(value: Any) -> Any:
    """Copy metadata for JSON, without session cookies.

    The analyser keeps a cookie jar in memory for the next download.  The
    LinkGrabber file must not contain it, or a Cookie header that a crawler
    rule may have added.  Other non-JSON values become strings so one odd
    field cannot block the whole save.
    """
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            name = str(key)
            lowered = name.lower()
            if lowered in _SECRET_META_KEYS:
                continue
            if lowered == "headers" and isinstance(item, dict):
                result[name] = {
                    str(header): _persisted_meta(text)
                    for header, text in item.items()
                    if str(header).lower() not in _SECRET_HEADER_NAMES
                }
                continue
            result[name] = _persisted_meta(item)
        return result
    if isinstance(value, (list, tuple)):
        return [_persisted_meta(item) for item in value]
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    return str(value)


@dataclass
class GrabLink:
    url: str
    uid: str = field(default_factory=new_uid)
    name: str = ""
    size: int | None = None
    host: str = ""
    engine: str = "http"
    availability: str = "unknown"
    comment: str = ""
    referer: str = ""
    folder: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def display_name(self) -> str:
        return self.name or self.url

    # --------------------------------------------------------------- serialize
    def to_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "uid": self.uid,
            "name": self.name,
            "size": self.size,
            "host": self.host,
            "engine": self.engine,
            "availability": self.availability,
            "comment": self.comment,
            "referer": self.referer,
            "folder": self.folder,
            "meta": _persisted_meta(self.meta),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "GrabLink":
        if not isinstance(data, dict):
            raise ValueError("grab link is not an object")
        url = _text(data.get("url")).strip()
        if not url:
            raise ValueError("grab link has no URL")
        size = data.get("size")
        if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
            size = None
        meta = data.get("meta")
        if not isinstance(meta, dict):
            meta = {}
        return cls(
            url=url,
            uid=_text(data.get("uid")) or new_uid(),
            name=_text(data.get("name")),
            size=size,
            host=_text(data.get("host")) or host_label(url),
            engine=_text(data.get("engine")) or "http",
            availability=_text(data.get("availability")) or "unknown",
            comment=_text(data.get("comment")),
            referer=_text(data.get("referer")),
            folder=normalise_folder(_text(data.get("folder"))),
            meta=dict(_persisted_meta(meta)),
        )


@dataclass
class GrabPackage:
    key: str
    name: str
    comment: str = ""
    folder: str = ""
    uid: str = field(default_factory=new_uid)
    links: list[GrabLink] = field(default_factory=list)

    @property
    def total_size(self) -> int | None:
        sizes = [link.size for link in self.links if link.size]
        return sum(sizes) if sizes else None

    def effective_folder(self, link: GrabLink) -> str:
        """Destination for *link*: its own override or the package folder."""
        return link.folder or self.folder

    # --------------------------------------------------------------- serialize
    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "name": self.name,
            "comment": self.comment,
            "folder": self.folder,
            "uid": self.uid,
            "links": [link.to_dict() for link in self.links],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "GrabPackage":
        if not isinstance(data, dict):
            raise ValueError("grab package is not an object")
        name = _text(data.get("name")) or "Package"
        key = _text(data.get("key")) or name
        links: list[GrabLink] = []
        seen_urls: set[str] = set()
        raw_links = data.get("links")
        if isinstance(raw_links, list):
            for raw in raw_links[:MAX_LINKS]:
                try:
                    link = GrabLink.from_dict(raw)
                except (TypeError, ValueError):
                    continue
                if link.url in seen_urls:
                    continue
                seen_urls.add(link.url)
                links.append(link)
        return cls(
            key=key,
            name=name,
            comment=_text(data.get("comment")),
            folder=_text(data.get("folder")),
            uid=_text(data.get("uid")) or new_uid(),
            links=links,
        )


@dataclass
class _RunState:
    """State owned by one analysis run until its done event arrives."""

    packages: set[str] = field(default_factory=set)
    added: list[str] = field(default_factory=list)
    final_status: str = ""


class LinkGrabber(QObject):
    changed = pyqtSignal()
    status = pyqtSignal(str)
    finished = pyqtSignal(int)  # number of packages added

    def __init__(self, settings: Settings, accounts: AccountStore,
                 parent: QObject | None = None,
                 store_path: Path | None = None,
                 agent_log: AgentLog | None = None) -> None:
        super().__init__(parent)
        self.settings = settings
        self.accounts = accounts
        self._agent_log = agent_log
        self._store_path = Path(store_path) if store_path is not None else None
        self._generation = 0
        self.packages: list[GrabPackage] = []
        self._by_key: dict[str, GrabPackage] = {}
        self._events: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        self._analyzer: Analyzer | None = None
        self._run = 0
        self._runs: dict[int, _RunState] = {}
        self.last_added_uids: list[str] = []
        self.last_merge_error = ""
        self._busy = False
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(SAVE_DELAY_MS)
        self._save_timer.timeout.connect(self.save)
        self._stopped = False
        self._load()
        self.changed.connect(self._schedule_save)
        self._timer = QTimer(self)
        self._timer.setInterval(200)
        self._timer.timeout.connect(self._drain)
        self._timer.start()

    # ------------------------------------------------------------------ public
    @property
    def busy(self) -> bool:
        return self._busy

    def link_count(self) -> int:
        return sum(len(package.links) for package in self.packages)

    def urls(self) -> set[str]:
        """URLs already waiting in the LinkGrabber."""
        return {link.url for package in self.packages for link in package.links}

    def add_urls(self, urls: list[str]) -> int:
        cleaned = [url.strip() for url in urls if url and url.strip()]
        if not cleaned:
            return 0
        self._start(cleaned)
        return len(cleaned)

    def clear(self) -> None:
        self.packages.clear()
        self._by_key.clear()
        self.changed.emit()
        self.save(force=True)

    def remove_links(self, uids: set[str]) -> None:
        changed = False
        kept: list[GrabPackage] = []
        for package in self.packages:
            keep = [link for link in package.links if link.uid not in uids]
            if len(keep) != len(package.links):
                package.links = keep
                changed = True
            if package.links:
                kept.append(package)
            else:
                # Forget the key as well, or later results from the same
                # analysis would attach to a package nobody can see.
                self._by_key.pop(package.key, None)
        self.packages = kept
        if changed:
            self.changed.emit()
            # Removing the last link is an explicit user action, so it may
            # write an empty store.  Background saves stay guarded.
            self.save(force=True)

    def find_link(self, uid: str) -> tuple[GrabPackage, GrabLink] | None:
        for package in self.packages:
            for link in package.links:
                if link.uid == uid:
                    return package, link
        return None

    def rename_link(self, uid: str, name: str) -> bool:
        """Rename a grabbed file before it is moved to Downloads."""
        found = self.find_link(uid)
        if found is None:
            return False
        _package, link = found
        updated = sanitize_filename(name, link.name or link.url)
        if not updated or updated == link.name:
            return False
        link.name = updated
        self.changed.emit()
        return True

    def set_quality(self, uid: str, choice: dict | None) -> bool:
        """Store a pre-download quality pick on a grabbed yt-dlp link.

        The choice travels in ``meta`` so moving the package to Downloads (and
        any pause/retry later) keeps the same format selector and container.
        """
        found = self.find_link(uid)
        if found is None:
            return False
        _package, link = found
        if link.engine != "ytdlp":
            return False
        if not apply_quality(link, choice):
            return False
        self.changed.emit()
        return True

    def set_package_folder(self, keys: list[str], folder: str) -> int:
        """Set (or clear) the download folder for the selected packages."""
        return self.set_selection_folder(keys, set(), folder)

    def set_selection_folder(self, keys: list[str], uids: set[str] | list[str],
                             folder: str) -> int:
        """Set (or clear) the download folder for selected packages and links.

        A selected package row applies to the whole package and clears any
        per-link folder overrides inside it.  A selected link row changes only
        that link, so mixed selections keep their own destinations.
        """
        wanted_keys = set(keys or ())
        wanted_uids = set(uids or ())
        changed = 0
        value = normalise_folder(folder)
        for package in self.packages:
            if package.key in wanted_keys:
                package_changed = package.folder != value
                package.folder = value
                for link in package.links:
                    if link.folder:
                        link.folder = ""
                        package_changed = True
                if package_changed:
                    changed += 1
                continue
            for link in package.links:
                if link.uid in wanted_uids and link.folder != value:
                    link.folder = value
                    changed += 1
        if changed:
            self.changed.emit()
        return changed

    def merge_packages(self, keys: list[str]) -> int:
        """Merge selected packages into the first one, de-duplicating URLs.

        Returns the number of packages merged away.  A single package has one
        folder, so packages with different folders are refused instead of
        silently rerouting one package's links into another package's path.
        """
        self.last_merge_error = ""
        unique_keys = list(dict.fromkeys(keys))
        selected = [package for package in self.packages if package.key in unique_keys]
        if len(selected) < 2:
            return 0
        folders = {effective_destination(
            package.name, package.folder,
            folder_per_package=self.settings.folder_per_package,
        ) for package in selected}
        if len(folders) > 1:
            labels = ", ".join(sorted(folder or "(default)" for folder in folders))
            self.last_merge_error = (
                f"Cannot merge packages with different download folders ({labels}). "
                "Set the same folder first."
            )
            return 0
        destination = selected[0]
        merged = 0
        for package in selected[1:]:
            existing_urls = {link.url for link in destination.links}
            for link in package.links:
                if link.url in existing_urls:
                    continue
                destination.links.append(link)
                existing_urls.add(link.url)
            if package.comment:
                if destination.comment and package.comment not in destination.comment:
                    destination.comment = f"{destination.comment}  {package.comment}"
                elif not destination.comment:
                    destination.comment = package.comment
            self.packages.remove(package)
            self._by_key.pop(package.key, None)
            merged += 1
        if merged:
            self.changed.emit()
            self.save()
        return merged

    def selected_items(self, uids: set[str]) -> list[dict]:
        items: list[dict] = []
        for package in self.packages:
            for link in package.links:
                if link.uid in uids:
                    items.append({
                        "url": link.url,
                        "name": link.name,
                        "size": link.size,
                        "host": link.host,
                        "engine": link.engine,
                        "comment": link.comment,
                        "referer": link.referer,
                        "meta": link.meta,
                    })
        return items

    def packages_for(self, uids: set[str]) -> list[tuple[GrabPackage, list[GrabLink]]]:
        result = []
        for package in self.packages:
            selected = [link for link in package.links if link.uid in uids]
            if selected:
                result.append((package, selected))
        return result

    def stop(self) -> None:
        if self._analyzer is not None:
            self._analyzer.stop()
        if self._stopped:
            return
        self._stopped = True
        self.save()

    # ------------------------------------------------------------------ persistence
    @staticmethod
    def _has_packages(data: Any) -> bool:
        if not isinstance(data, dict):
            return False
        packages = data.get("packages", [])
        if not isinstance(packages, list):
            return False
        return any(isinstance(package, dict) and package.get("links")
                   for package in packages)

    def _disk_state(self) -> tuple[bool, int]:
        data = read_json(self._store_path, {})
        generation = data.get("generation", 0) if isinstance(data, dict) else 0
        if isinstance(generation, bool) or not isinstance(generation, int) \
                or generation < 0:
            generation = 0
        return self._has_packages(data), generation

    def _backup_store(self) -> None:
        """Keep the previous non-empty file so a bad save can be recovered."""
        if self._store_path is None or not self._store_path.exists():
            return
        backup = self._store_path.with_name(self._store_path.name + ".bak")
        try:
            current = read_json(self._store_path, {})
            previous = read_json(backup, {}) if backup.exists() else {}
            if not self._has_packages(current) and self._has_packages(previous):
                # A clear wrote an empty current file.  Keep the last good
                # backup instead of replacing it during the following stop.
                return
            shutil.copy2(self._store_path, backup)
        except OSError as exc:
            log.warning("could not back up the LinkGrabber: %s", exc)

    def save(self, *, force: bool = False) -> None:
        """Write the grabbed packages, but never let a stale or empty state win.

        A loaded store can become empty through a bug, a stale second writer,
        or an interrupted startup.  Only an explicit clear/remove action may
        replace a non-empty file with an empty one.  A generation check and a
        file lock stop two loaded instances from reviving stale data.
        """
        if self._store_path is None:
            return
        self._save_timer.stop()
        payload = {
            "version": GRABBER_VERSION,
            "packages": [package.to_dict() for package in self.packages
                         if package.links],
        }
        lock_path = self._store_path.with_name(self._store_path.name + ".lock")
        try:
            with open(lock_path, "a+", encoding="utf-8") as lock:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
                try:
                    disk_has_packages, disk_generation = self._disk_state()
                    if disk_generation != self._generation:
                        log.warning(
                            "refusing stale LinkGrabber save: disk generation %s, "
                            "loaded generation %s",
                            disk_generation, self._generation)
                        return
                    if not force and not payload["packages"] and disk_has_packages:
                        log.warning(
                            "refusing to replace a non-empty LinkGrabber with an empty one")
                        return
                    self._backup_store()
                    next_generation = self._generation + 1
                    payload["generation"] = next_generation
                    write_json(self._store_path, payload, mode=0o600)
                    # write_json keeps the old file when a rename fails.  Do
                    # not advance the in-memory generation unless the new
                    # file is really on disk, or the next save would look
                    # stale and never retry.
                    _, written_generation = self._disk_state()
                    if written_generation == next_generation:
                        self._generation = next_generation
                    else:
                        log.warning("LinkGrabber save did not reach the disk")
                finally:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        except OSError as exc:
            log.warning("could not lock or save the LinkGrabber: %s", exc)
        except (TypeError, ValueError) as exc:
            # Bad metadata must never stop a quit or break the LinkGrabber.
            log.warning("could not save the LinkGrabber: %s", exc)

    def _schedule_save(self) -> None:
        if (self._store_path is not None and not self._stopped
                and not self._save_timer.isActive()):
            self._save_timer.start()

    def _load(self) -> None:
        if self._store_path is None:
            return
        data = read_json(self._store_path, {})
        if not isinstance(data, dict):
            return
        generation = data.get("generation", 0)
        if isinstance(generation, int) and not isinstance(generation, bool) \
                and generation >= 0:
            self._generation = generation
        version = data.get("version")
        if isinstance(version, int) and version > GRABBER_VERSION:
            log.warning("grabber.json version %s is newer than %s; "
                        "loading the known fields", version, GRABBER_VERSION)
        raw_packages = data.get("packages", [])
        if not isinstance(raw_packages, list):
            return
        truncated = len(raw_packages) > MAX_PACKAGES
        packages: list[GrabPackage] = []
        by_key: dict[str, GrabPackage] = {}
        used_uids: set[str] = set()
        total_links = 0
        for raw in raw_packages[:MAX_PACKAGES]:
            try:
                package = GrabPackage.from_dict(raw)
            except (TypeError, ValueError):
                continue
            links: list[GrabLink] = []
            for link in package.links:
                if total_links >= MAX_LINKS:
                    break
                if link.uid in used_uids:
                    link.uid = new_uid()
                used_uids.add(link.uid)
                links.append(link)
                total_links += 1
            if not links:
                continue
            package.links = links
            if package.key in by_key:
                base = package.key
                number = 2
                while f"{base} ({number})" in by_key:
                    number += 1
                package.key = f"{base} ({number})"
            packages.append(package)
            by_key[package.key] = package
            if total_links >= MAX_LINKS:
                truncated = True
                break
        self.packages = packages
        self._by_key = by_key
        if truncated:
            log.warning("grabber.json was truncated to %s package(s) and %s link(s)",
                        len(packages), total_links)
        if packages:
            log.info("restored %s grabbed package(s), %s link(s)",
                     len(packages), total_links)

    # ------------------------------------------------------------------ analysis
    def _start(self, urls: list[str]) -> None:
        if self._analyzer is not None:
            self._analyzer.stop()
        self._run += 1
        run = self._run
        self._runs[run] = _RunState()
        self._analyzer = Analyzer(self.settings, self.accounts, self._emitter(run),
                                  agent_log=self._agent_log)
        self._busy = True
        self.status.emit("Checking links\u2026")
        analyzer = self._analyzer

        def work() -> None:
            try:
                analyzer.run(urls)
            except Exception:
                log.exception("analyzer crashed")
                self._events.put(("done", {"text": "", "run": run}))
            finally:
                if self._analyzer is analyzer:
                    self._analyzer = None

        self._thread = threading.Thread(target=work, name="linkgrabber", daemon=True)
        self._thread.start()

    def _emitter(self, run: int):
        def emit(kind: str, **payload) -> None:
            payload["run"] = run
            self._events.put((kind, payload))
        return emit

    def _package_for(self, key: str, name: str, comment: str = "") -> GrabPackage:
        package = self._by_key.get(key)
        if package is None or package not in self.packages:
            package = GrabPackage(key=key, name=name, comment=comment)
            self._by_key[key] = package
            self.packages.append(package)
        return package

    def _drop_empty_packages(self, touched: set[str]) -> list[str]:
        """Remove finished analysis packages that never produced a link."""
        dropped: list[str] = []
        if not touched:
            return dropped
        kept = []
        for package in self.packages:
            if package.key in touched and not package.links:
                dropped.append(package.name)
                self._by_key.pop(package.key, None)
                continue
            kept.append(package)
        self.packages = kept
        return dropped

    def _drain(self) -> None:
        dirty = False
        for _ in range(300):
            try:
                kind, payload = self._events.get_nowait()
            except queue.Empty:
                break
            run = payload.get("run")
            current = run is None or run == self._run
            state = self._runs.get(run)
            if state is None:
                state = _RunState()
                if run is not None:
                    self._runs[run] = state
            # Results from a superseded run are still real links the user asked
            # for, so keep them; only status text and completion are newer-run
            # concerns.
            if kind == "status":
                text = str(payload.get("text") or "")
                if payload.get("final"):
                    state.final_status = text
                if current:
                    self.status.emit(text)
            elif kind == "package":
                key = str(payload.get("key") or "")
                package = self._package_for(
                    key, str(payload.get("name") or "Package"),
                    str(payload.get("comment") or ""),
                )
                if payload.get("name"):
                    package.name = str(payload["name"])
                if payload.get("comment"):
                    package.comment = str(payload["comment"])
                state.packages.add(key)
                dirty = True
            elif kind == "link":
                key = str(payload.get("key") or "")
                candidate: Candidate = payload.get("candidate")
                if candidate is None:
                    continue
                package = self._package_for(
                    key, package_name_for_url(candidate.url))
                if any(link.url == candidate.url for link in package.links):
                    continue
                media = candidate.meta.get("media")
                link = GrabLink(
                    url=candidate.url,
                    name=ts_source_output_name(
                        candidate.name,
                        package.name,
                        content_type=str(candidate.meta.get("content_type") or ""),
                        media_ext=str(media.get("ext") or "") if isinstance(media, dict) else "",
                    ),
                    size=candidate.size,
                    host=candidate.host,
                    engine=candidate.engine,
                    availability=candidate.availability,
                    comment=candidate.comment,
                    referer=candidate.referer,
                    meta=candidate.meta,
                )
                package.links.append(link)
                state.added.append(link.uid)
                dirty = True
            elif kind == "done":
                # A page whose only links were unplayable extractor matches
                # leaves an empty package behind; drop it instead of showing a
                # dead-end row the user cannot move. This must happen for a
                # superseded run too, or its empty package leaks.
                state = self._runs.pop(run, state)
                dropped = self._drop_empty_packages(state.packages)
                if dropped:
                    dirty = True
                if not current:
                    continue
                self._busy = False
                self.last_added_uids = state.added
                text = str(payload.get("text") or "")
                if text:
                    self.status.emit(text)
                elif dropped:
                    self.status.emit(state.final_status or
                                     f"No downloadable links in {', '.join(dropped)}")
                else:
                    self.status.emit(text)
                self.finished.emit(len(self.packages))
                dirty = True
        if dirty:
            self.changed.emit()


__all__ = ["GrabLink", "GrabPackage", "LinkGrabber"]
