"""Asynchronous, self-healing clipboard acquisition for the LinkGrabber.

On KDE Wayland the core data device only offers the selection to the focused
client.  Klipper owns the clipboard and exposes it over D-Bus, so it is the
only source that can see changes while JDLite is unfocused.  Reads here are
asynchronous: a slow or dead Klipper never blocks Qt's event loop, and a lost
service is rediscovered on later polls.

Without Klipper this source never touches QClipboard in the background.  The
Qt signal is only read while the window is active, and explicit actions (start,
Analyze clipboard, Paste) may request the current text directly.
"""
from __future__ import annotations

import logging
from collections.abc import Callable

from PyQt6.QtCore import QObject, QTimer, pyqtSignal, pyqtSlot

try:
    from PyQt6.QtDBus import (
        QDBusConnection,
        QDBusInterface,
        QDBusPendingCallWatcher,
        QDBusPendingReply,
    )
except ImportError:  # pragma: no cover - PyQt6 normally ships QtDBus
    QDBusConnection = None
    QDBusInterface = None
    QDBusPendingCallWatcher = None
    QDBusPendingReply = None

log = logging.getLogger(__name__)

KLIPPER_SERVICE = "org.kde.klipper"
KLIPPER_PATH = "/klipper"
KLIPPER_INTERFACE = "org.kde.klipper.klipper"
DEFAULT_TIMEOUT_MS = 1000
DEFAULT_REDISCOVER_TICKS = 10

ReadCallback = Callable[[str | None, str], None]
TextCallback = Callable[[str], None]


class KlipperClient(QObject):
    """One non-blocking Klipper connection.

    ``read`` starts at most one D-Bus request at a time.  If another callback
    arrives while it is in flight it is queued and receives the same result.
    A watchdog covers a service that never answers even though the request is
    asynchronous, so a stalled clipboard cannot leave the source unusable.
    """

    changed = pyqtSignal()

    def __init__(self, parent: QObject | None = None,
                 timeout_ms: int = DEFAULT_TIMEOUT_MS) -> None:
        super().__init__(parent)
        self._interface: QDBusInterface | None = None
        self._watcher: QDBusPendingCallWatcher | None = None
        self._reply: QDBusPendingReply | None = None
        self._callbacks: list[ReadCallback] = []
        self._closed = False
        self._timeout = QTimer(self)
        self._timeout.setSingleShot(True)
        self._timeout.setInterval(max(1, int(timeout_ms)) + 250)
        self._timeout.timeout.connect(self._on_timeout)
        if (QDBusConnection is None or QDBusInterface is None
                or QDBusPendingCallWatcher is None or QDBusPendingReply is None):
            return
        try:
            bus = QDBusConnection.sessionBus()
            if not bus.isConnected():
                return
            interface = QDBusInterface(
                KLIPPER_SERVICE, KLIPPER_PATH, KLIPPER_INTERFACE, bus, self)
            if not interface.isValid():
                interface.deleteLater()
                return
            interface.setTimeout(max(1, int(timeout_ms)))
            try:
                bus.connect(
                    KLIPPER_SERVICE, KLIPPER_PATH, KLIPPER_INTERFACE,
                    "clipboardHistoryUpdated", self._on_changed)
            except (RuntimeError, TypeError):
                log.debug("could not subscribe to Klipper clipboard signals",
                          exc_info=True)
        except (RuntimeError, TypeError):
            log.debug("could not create the Klipper clipboard bridge", exc_info=True)
            return
        self._interface = interface

    @pyqtSlot()
    def _on_changed(self) -> None:
        self.changed.emit()

    def is_valid(self) -> bool:
        if self._closed or self._interface is None:
            return False
        try:
            return bool(self._interface.isValid())
        except RuntimeError:
            return False

    def read(self, callback: ReadCallback) -> bool:
        """Queue or start a read.  The callback always runs on the GUI thread."""
        if not self.is_valid():
            return False
        self._callbacks.append(callback)
        if self._watcher is not None:
            return True
        try:
            call = self._interface.asyncCall("getClipboardContents")
        except (RuntimeError, TypeError):
            self._finish(None, "org.freedesktop.DBus.Error.Failed")
            return True
        try:
            pending = QDBusPendingReply(call)
            watcher = QDBusPendingCallWatcher(call, self)
        except (RuntimeError, TypeError):
            self._finish(None, "org.freedesktop.DBus.Error.Failed")
            return True
        self._reply = pending
        self._watcher = watcher
        self._timeout.start()
        watcher.finished.connect(self._on_finished)
        return True

    def _on_finished(self, watcher: QDBusPendingCallWatcher) -> None:
        if watcher is not self._watcher:
            watcher.deleteLater()
            return
        self._watcher = None
        self._timeout.stop()
        pending = self._reply
        self._reply = None
        try:
            if pending is None:
                raise RuntimeError("no pending reply")
            reply = pending.reply()
            error = reply.errorName()
            text: str | None = None
            if not error:
                arguments = reply.arguments()
                if arguments and isinstance(arguments[0], str):
                    text = arguments[0]
                else:
                    text = ""
        except (RuntimeError, TypeError):
            error = "org.freedesktop.DBus.Error.Failed"
            text = None
        watcher.deleteLater()
        self._finish(text, error)

    def _on_timeout(self) -> None:
        if self._watcher is None:
            return
        watcher = self._watcher
        self._watcher = None
        self._reply = None
        watcher.deleteLater()
        self._finish(None, "org.freedesktop.DBus.Error.Timeout")

    def _finish(self, text: str | None, error: str) -> None:
        callbacks, self._callbacks = self._callbacks, []
        for callback in callbacks:
            try:
                callback(text, error)
            except Exception:  # a UI callback must not break later readers
                log.exception("clipboard callback failed")

    def close(self) -> None:
        self._closed = True
        self._timeout.stop()
        callbacks, self._callbacks = self._callbacks, []
        for callback in callbacks:
            try:
                callback(None, "org.freedesktop.DBus.Error.Disconnected")
            except Exception:
                log.exception("clipboard close callback failed")
        if self._watcher is not None:
            self._watcher.deleteLater()
            self._watcher = None
        self._reply = None
        if self._interface is not None:
            self._interface.deleteLater()
            self._interface = None
        self.deleteLater()


class ClipboardSource(QObject):
    """Own the clipboard source, its discovery schedule and no-blocking policy.

    ``poll`` is driven by the window's UI tick.  It only polls while enabled
    and only reads Klipper when a bridge exists; it never falls back to
    QClipboard in the background.  A bridge that fails is dropped and the
    factory is retried on a later poll, so a late or restarted Klipper is
    adopted without restarting the application.
    """

    textAvailable = pyqtSignal(str)

    def __init__(self, enabled: bool = True,
                 qt_reader: Callable[[], str] | None = None,
                 window_active: Callable[[], bool] | None = None,
                 bridge_factory: Callable[[], KlipperClient] | None = None,
                 rediscover_ticks: int = DEFAULT_REDISCOVER_TICKS,
                 parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._enabled = bool(enabled)
        self._qt_reader = qt_reader
        self._window_active = window_active
        self._bridge_factory = bridge_factory or (lambda: KlipperClient(parent=self))
        self._rediscover_ticks = max(1, int(rediscover_ticks))
        self._discovery_wait = 0
        self._bridge: KlipperClient | None = None
        self._poll_pending = False
        self._needs_baseline = False
        self._last_text: str | None = None
        self._force_emit = False
        self._repeat_allowed = False
        self._stopped = False
        self.last_error = ""

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def bridge_available(self) -> bool:
        return self._bridge is not None and self._bridge.is_valid()

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)

    def consume(self, text: str) -> None:
        """Record text that JDLite put on the clipboard itself.

        A URL copied from the download list must not come back as a new grab.
        The source stays the single owner of the last-seen text.
        """
        if self._stopped:
            return
        self._last_text = text
        self._needs_baseline = False
        self._force_emit = False
        self._repeat_allowed = False

    def rearm(self) -> None:
        """Allow one later copy event to announce text already seen.

        A manual LinkGrabber clear calls this so copying the same links again
        can fill the list.  Polling the untouched clipboard stays quiet: the
        clipboard must report a copy before the repeat is emitted.
        """
        if self._stopped:
            return
        self._repeat_allowed = True
        self._force_emit = False

    def poll(self) -> None:
        """Advance discovery/read once; never blocks waiting for a reply."""
        if self._stopped or not self._enabled:
            return
        if self._bridge is None:
            if self._discovery_wait > 0:
                self._discovery_wait -= 1
                return
            self._discover()
        if self._bridge is not None and not self._poll_pending:
            self._poll_pending = True
            if not self._bridge.read(self._on_background_read):
                self._poll_pending = False
                self._lose_bridge("Klipper bridge became invalid")

    def request_text(self, callback: TextCallback, allow_qt: bool = True) -> None:
        """Request current text, optionally allowing a foreground Qt fallback.

        Startup passes ``allow_qt=False`` so a hidden launch never reads
        QClipboard.  Paste and Analyze use the default because the user just
        clicked; even then Qt is only read while the window is active.
        """
        if self._stopped:
            callback("")
            return
        if self._bridge is None:
            self._discover()
        bridge = self._bridge
        if bridge is not None and bridge.read(
                lambda text, error: self._on_request_result(
                    text, error, callback, allow_qt)):
            return
        if bridge is not None:
            bridge.close()
        self._bridge = None
        if not allow_qt:
            # With no bridge at startup there is no way to read the current
            # selection without blocking, so suppress the first read when a
            # bridge appears later: it is still the pre-launch clipboard.
            self._needs_baseline = True
            callback("")
            return
        text = self._read_qt() if self._can_read_qt() else ""
        # An explicit read is the newest text the source has seen; the next
        # unchanged poll must not re-announce it.
        self._last_text = text
        self._repeat_allowed = False
        callback(text)

    def qt_changed(self) -> None:
        """Handle Qt's fallback signal without doing a background read."""
        if self._stopped or not self._enabled or self._bridge is not None:
            return
        if not self._can_read_qt():
            return
        self._needs_baseline = False
        self._force_emit = False
        text = self._read_qt()
        if text == self._last_text and not self._repeat_allowed:
            # Qt also signals when the same contents are set again.  Paste or
            # Analyze already consumed this text; announcing it again would
            # turn that explicit action into a second automatic grab.  After a
            # manual clear, one repeat copy is allowed instead.
            return
        self._repeat_allowed = False
        # Record even an empty read: clearing the clipboard makes a later
        # copy of the same text new again (the Klipper path does the same).
        self._last_text = text
        if not text:
            return
        self.textAvailable.emit(text)

    def stop(self) -> None:
        self._stopped = True
        self._poll_pending = False
        self._repeat_allowed = False
        if self._bridge is not None:
            self._bridge.close()
            self._bridge = None

    def _discover(self) -> None:
        self._discovery_wait = self._rediscover_ticks
        try:
            bridge = self._bridge_factory()
        except Exception:
            log.debug("Klipper discovery failed", exc_info=True)
            return
        if bridge is None:
            return
        try:
            valid = bridge.is_valid()
        except Exception:
            valid = False
        if not valid:
            bridge.close()
            return
        self._bridge = bridge
        changed = getattr(bridge, "changed", None)
        if changed is not None:
            changed.connect(self._on_bridge_changed)

    def _on_bridge_changed(self) -> None:
        # A copy observed after the bridge was adopted is new, not the
        # pre-launch clipboard we are waiting to baseline.  A startup read
        # already in flight must announce its result even if it equals text
        # seen before.  Klipper also emits this signal when the same contents
        # are set again, so a background read still compares the text.
        self._needs_baseline = False
        self._force_emit = True

    def _on_background_read(self, text: str | None, error: str) -> None:
        self._poll_pending = False
        if error:
            self._lose_bridge(error)
            return
        if text is None:
            return
        if self._needs_baseline:
            # The first text from a bridge adopted after startup is the
            # pre-launch clipboard, not a new copy.  Remember it so the next
            # identical poll is not mistaken for a fresh copy.
            self._needs_baseline = False
            self._force_emit = False
            self._last_text = text
            return
        # clipboardHistoryUpdated also fires when the same contents are set
        # again, so a signal alone does not prove the text changed.  An
        # explicit Paste or Analyze already consumed this text; announcing it
        # again would turn that action into a second grab.  After a manual
        # clear, one forced copy of the same text is announced instead.
        force_emit = self._force_emit
        self._force_emit = False
        if text == self._last_text and not (force_emit and self._repeat_allowed):
            return
        self._repeat_allowed = False
        self._last_text = text
        if self._enabled:
            self.textAvailable.emit(text)

    def _on_request_result(self, text: str | None, error: str,
                           callback: TextCallback, allow_qt: bool) -> None:
        if self._stopped:
            callback("")
            return
        if error:
            self._lose_bridge(error)
            if not allow_qt and not self._force_emit:
                self._needs_baseline = True
            readable = allow_qt and self._can_read_qt()
            text = self._read_qt() if readable else ""
            if readable:
                # The explicit action has consumed this fallback text.  A
                # later bridge read of the same text must not announce it.
                self._last_text = text
                self._needs_baseline = False
                self._force_emit = False
                self._repeat_allowed = False
            callback(text)
            return
        value = text or ""
        if not allow_qt and self._force_emit:
            # The clipboard changed while startup's read was in flight.  This
            # result is a genuine copy, not the pre-launch baseline, so the
            # startup callback must not record it as old and the copy must be
            # announced once.
            self._force_emit = False
            self._needs_baseline = False
            self._last_text = value
            self._repeat_allowed = False
            callback("")
            if self._enabled and value:
                self.textAvailable.emit(value)
            return
        # Startup and explicit Analyze/Paste reads both establish the newest
        # text; remembering it keeps later unchanged polls from re-announcing
        # it.  Startup's read remains the pre-launch baseline.
        self._needs_baseline = False
        self._force_emit = False
        self._last_text = value
        if allow_qt:
            # A startup read (allow_qt=False) may finish after a manual clear
            # armed a repeat; it must not consume that allowance.
            self._repeat_allowed = False
        callback(value)

    def _lose_bridge(self, error: str) -> None:
        self.last_error = error or "clipboard bridge failed"
        self._poll_pending = False
        if self._bridge is not None:
            self._bridge.close()
            self._bridge = None
        # Try again on the next poll rather than silently staying focus-bound.
        self._discovery_wait = 0

    def _can_read_qt(self) -> bool:
        if self._window_active is None:
            return False
        try:
            return bool(self._window_active())
        except Exception:
            return False

    def _read_qt(self) -> str:
        if self._qt_reader is None:
            return ""
        try:
            return self._qt_reader() or ""
        except Exception:
            log.debug("Qt clipboard read failed", exc_info=True)
            return ""
