"""LinkGrabber: holds analysed candidates until the user moves them over."""
from __future__ import annotations

import logging
import queue
import threading
from dataclasses import dataclass, field
from typing import Any

from PyQt6.QtCore import QObject, QTimer, pyqtSignal

from .accounts import AccountStore
from .config import Settings
from .destinations import (effective_folder as effective_destination,
                           normalise_folder)
from .extractor import Analyzer, Candidate
from .models import apply_quality, new_uid
from .net import format_size, sanitize_filename, ts_source_output_name
from .plugins import host_label

log = logging.getLogger(__name__)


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
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def display_name(self) -> str:
        return self.name or self.url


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

    @property
    def size_label(self) -> str:
        if not self.links:
            return ""
        return format_size(self.total_size) if self.total_size else "?"


class LinkGrabber(QObject):
    changed = pyqtSignal()
    status = pyqtSignal(str)
    finished = pyqtSignal(int)  # number of packages added

    def __init__(self, settings: Settings, accounts: AccountStore,
                 parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.settings = settings
        self.accounts = accounts
        self.packages: list[GrabPackage] = []
        self._by_key: dict[str, GrabPackage] = {}
        self._events: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        self._analyzer: Analyzer | None = None
        self._run = 0
        self._run_added: dict[int, list[str]] = {}
        self._run_packages: dict[int, set[str]] = {}
        self.last_added_uids: list[str] = []
        self.last_merge_error = ""
        self._busy = False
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
        wanted = set(keys)
        changed = 0
        value = normalise_folder(folder)
        for package in self.packages:
            if package.key not in wanted or package.folder == value:
                continue
            package.folder = value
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

    # ------------------------------------------------------------------ analysis
    def _start(self, urls: list[str]) -> None:
        if self._analyzer is not None:
            self._analyzer.stop()
        self._run += 1
        run = self._run
        self._run_added.clear()
        self._run_packages.clear()
        self._analyzer = Analyzer(self.settings, self.accounts, self._emitter(run))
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
            # Results from a superseded run are still real links the user asked
            # for, so keep them; only status text and completion are newer-run
            # concerns.
            if kind == "status":
                if current:
                    self.status.emit(str(payload.get("text") or ""))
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
                if run is not None:
                    self._run_packages.setdefault(run, set()).add(key)
                dirty = True
            elif kind == "link":
                key = str(payload.get("key") or "")
                candidate: Candidate = payload.get("candidate")
                if candidate is None:
                    continue
                package = self._package_for(key, host_label(candidate.url))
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
                if run is not None:
                    self._run_added.setdefault(run, []).append(link.uid)
                dirty = True
            elif kind == "done":
                # A page whose only links were unplayable extractor matches
                # leaves an empty package behind; drop it instead of showing a
                # dead-end row the user cannot move. This must happen for a
                # superseded run too, or its empty package leaks.
                touched = self._run_packages.pop(run, set())
                dropped = self._drop_empty_packages(touched)
                if dropped:
                    dirty = True
                if not current:
                    continue
                self._busy = False
                self.last_added_uids = self._run_added.pop(run, [])
                text = str(payload.get("text") or "")
                self.status.emit(text)
                if dropped and not text:
                    self.status.emit(
                        f"No downloadable links in {', '.join(dropped)}")
                self.finished.emit(len(self.packages))
                dirty = True
        if dirty:
            self.changed.emit()


__all__ = ["GrabLink", "GrabPackage", "LinkGrabber"]
