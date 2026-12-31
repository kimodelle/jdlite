"""The main window: toolbar, Download list, LinkGrabber, log and tray."""
from __future__ import annotations

import logging
import threading
from dataclasses import fields
from pathlib import Path
from typing import Callable

from PyQt6.QtCore import QByteArray, QEvent, QSize, Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import (
    QAction,
    QDesktopServices,
    QKeySequence,
    QShortcut,
)
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QDockWidget,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QStatusBar,
    QStyle,
    QTabWidget,
    QToolBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..about import about_html
from ..accounts import AccountStore
from ..automove import AutoMovePolicy
from ..browser_challenge import BrowserChallengeDialog, webengine_status
from ..clipboardsource import ClipboardSource
from ..archive import missing_tool_packages
from ..config import APP_TITLE, APP_VERSION, UI_FILE, Settings, config_dir, save_settings
from ..engine_ytdlp import find_ytdlp
from ..extractor import extract_urls_from_text
from ..folderwatch import FolderWatch, FolderWatchQueue
from ..icons import app_icon, clear_cache, icon
from ..manager import (DownloadManager, OrphanSweepPlan,
                       plan_orphan_temp_sweep)
from ..grabber import LinkGrabber
from ..net import format_size, format_speed
from ..scheduler import Scheduler
from ..stats import StatsTracker
from ..store import read_json, write_json
from ..theme import apply_theme
from .captcha_panel import CaptchaPanel
from .crawler_rules_dialog import CrawlerRulesDialog
from .downloadview import COLUMN_LAYOUT_VERSION, DownloadTree
from .grabbview import CONTAINER_FILE_FILTER, LinkGrabberPanel
from .filters_dialog import FiltersDialog
from .quality_dialog import QualityDialog
from .logview import LogView
from .packagizer_dialog import PackagizerDialog
from .settings_dialog import SettingsDialog
from .accounts_dialog import AccountsDialog
from .scheduler_dialog import SchedulerDialog
from .stats_dialog import StatsDialog
from .tray import Tray
from .widgets import InfoLabel, SpeedGraph

log = logging.getLogger(__name__)


def _ask_name(parent: QWidget, title: str, label: str, text: str) -> str | None:
    """Ask for a new name in a field wide enough to show the current one.

    ``QInputDialog.getText`` keeps a fixed hint width, so a long file name is
    cut off.  Size the field to the pre-filled text, but keep the dialog on
    the screen for very long names.
    """
    dialog = QInputDialog(parent)
    dialog.setWindowTitle(title)
    dialog.setLabelText(label)
    dialog.setTextValue(text)
    edit = dialog.findChild(QLineEdit)
    if edit is not None:
        width = edit.fontMetrics().horizontalAdvance(text) + 40
        available = parent.screen().availableGeometry().width()
        edit.setMinimumWidth(max(320, min(width, available - 180)))
    accepted = dialog.exec() == QDialog.DialogCode.Accepted
    name = dialog.textValue().strip()
    dialog.deleteLater()
    return name if accepted else None


class MainWindow(QMainWindow):
    #: Background orphan sweep finished: (request, plan) on the UI thread.
    cleanErrorsPlanned = pyqtSignal(object, object)
    #: Gap between the toolbar download selectors, in pixels.
    TOOLBAR_GAP = 8

    def __init__(self, settings: Settings, accounts: AccountStore, stats: StatsTracker,
                 manager: DownloadManager, grabber: LinkGrabber, scheduler: Scheduler,
                 colors: dict[str, str], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.settings = settings
        self.accounts = accounts
        self.stats = stats
        self.manager = manager
        self.grabber = grabber
        self.scheduler = scheduler
        self._colors = colors
        self._really_quit = False
        # Set by the headless agent when this window is attached to its daemon.
        self.headless_stop: Callable[[], None] | None = None
        self.on_settings_saved: Callable[[], None] | None = None
        # The startup singleShot below owns the initial baseline; until it
        # runs, the first background text must be treated as pre-launch.
        self._clipboard_ready = False
        self._manual_clipboard_pending = False
        self._clipboard_source = ClipboardSource(
            enabled=settings.clipboard_monitor,
            qt_reader=lambda: QApplication.clipboard().text(),
            window_active=self.isActiveWindow,
            parent=self,
        )
        self._tray_note_shown = False
        self._captcha_pinned = False
        #: Embedded hCaptcha browser windows, keyed by challenge uid.
        self._challenge_browsers: dict[str, BrowserChallengeDialog] = {}
        self._pending_challenge_uid = ""
        self._clean_thread: threading.Thread | None = None
        self._action_icons: dict[str, str] = {}
        self._tray: Tray | None = None
        self._folder_watch_queue = FolderWatchQueue(
            is_busy=lambda: self.grabber.busy,
            submit=lambda urls: self._analyze(urls, focus=False),
            accepted_urls=lambda: (self.grabber.urls()
                                   | self.manager.urls_in_queue()),
            logger=self._log,
        )
        self._folder_watch = FolderWatch(
            known_urls=self._folder_watch_known,
            submit=self._folder_watch_queue.enqueue,
            logger=self._log,
            parent=self,
        )

        self.setWindowTitle(f"{APP_TITLE} — Download Manager")
        self.setWindowIcon(app_icon())
        self.resize(1280, 820)
        self.setDockOptions(QMainWindow.DockOption.AnimatedDocks
                            | QMainWindow.DockOption.AllowTabbedDocks)

        self._build_actions()
        self._build_menus()
        self._build_toolbar()
        # The toolbar overflows into its extension button when the window is
        # narrower than the full toolbar, so keep the original minimum size.
        self.setMinimumSize(920, 540)
        self._build_central()
        self._build_docks()
        self._build_statusbar()
        self._setup_tray()
        self._connect_signals()
        self._restore_ui()
        self._apply_settings_to_ui()
        self._refresh_all()
        QTimer.singleShot(0, self._startup_messages)

        self._ui_timer = QTimer(self)
        self._ui_timer.setInterval(700)
        self._ui_timer.timeout.connect(self._periodic)
        self._ui_timer.start()

    # ------------------------------------------------------------------ actions
    def _make_action(self, key: str, text: str, icon_name: str, slot,
                     shortcut: str | None = None, tip: str = "") -> QAction:
        action = QAction(text, self)
        self._action_icons[key] = icon_name
        action.setIcon(icon(icon_name, self._colors["text"], 32))
        action.setToolTip(tip or text)
        action.setStatusTip(tip or text)
        if shortcut:
            action.setShortcut(QKeySequence(shortcut))
        action.triggered.connect(lambda _checked=False: slot())
        self.addAction(action)
        self._actions[key] = action
        return action

    def _build_actions(self) -> None:
        self._actions: dict[str, QAction] = {}
        self._make_action("add", "Add links", "add", self._focus_add, "Ctrl+N",
                          "Add links to the LinkGrabber")
        self._make_action("start", "Start", "start", self._start_all, "Ctrl+R",
                          "Start or resume all downloads")
        self._make_action("pause", "Pause", "pause", self._pause_all,
                          "Ctrl+P", "Pause running downloads")
        self._make_action("stop", "Stop", "stop", self._stop_all,
                          "Ctrl+T", "Stop running downloads (partial files are kept)")
        self._make_action("remove", "Remove", "remove", self._remove_selected,
                          "Delete", "Remove the selected links from the list")
        self._make_action("settings", "Settings", "settings", self._open_settings)
        self._make_action("accounts", "Accounts", "account", self._open_accounts)
        self._make_action("scheduler", "Scheduler", "schedule", self._open_scheduler)
        self._make_action("stats", "Statistics", "graph", self._open_stats)
        self._make_action("clean", "Clean finished", "clean", self._clean_finished)
        self._make_action("clean_errors", "Clean errors", "clean", self._clean_errors,
                          tip="Remove failed downloads and orphaned temp files")
        self._make_action("captchas", "Hand-off", "captcha",
                          self._toggle_captcha_dock,
                          tip="Captcha hand-off queue")
        self._actions["captchas"].setCheckable(True)
        self._make_action("open_folder", "Open download folder", "folder",
                          self._open_download_dir)
        self._make_action("log", "Log", "info", self._apply_log_visibility, "Ctrl+L")
        self._actions["log"].setCheckable(True)
        self._actions["log"].setChecked(True)
        self._make_action("clipboard", "Clipboard", "clipboard", self._toggle_clipboard)
        self._actions["clipboard"].setCheckable(True)
        self._make_action("quit", "Quit", "stop", self._quit, "Ctrl+Q")
        self._make_action("check", "System check", "check", self._show_system_check)
        self.actions = self._actions

    def _build_menus(self) -> None:
        bar = self.menuBar()
        file_menu = bar.addMenu("&File")
        file_menu.addAction(self._actions["add"])
        container = QAction("Add container file…", self)
        container.triggered.connect(self._pick_container)
        file_menu.addAction(container)
        file_menu.addAction(self._actions["open_folder"])
        file_menu.addSeparator()
        file_menu.addAction(self._actions["quit"])

        downloads = bar.addMenu("&Downloads")
        downloads.addAction(self._actions["start"])
        downloads.addAction(self._actions["pause"])
        downloads.addAction(self._actions["stop"])
        downloads.addAction(self._actions["captchas"])
        downloads.addSeparator()
        force = QAction("Force download selection", self)
        force.triggered.connect(lambda: self._on_tree_action(
            "force", self.tree.selected_link_uids()))
        downloads.addAction(force)
        downloads.addAction(self._actions["remove"])
        remove_files = QAction("Remove and delete files", self)
        remove_files.triggered.connect(lambda: self._remove_selected(delete_files=True))
        downloads.addAction(remove_files)
        downloads.addAction(self._actions["clean"])
        downloads.addAction(self._actions["clean_errors"])
        downloads.addSeparator()
        select_all = QAction("Select all", self)
        select_all.setShortcut(QKeySequence("Ctrl+Shift+A"))
        select_all.triggered.connect(self._select_all)
        downloads.addAction(select_all)

        grab = bar.addMenu("&LinkGrabber")
        analyze = QAction("Analyze clipboard", self)
        analyze.triggered.connect(self._analyze_clipboard)
        grab.addAction(analyze)
        move = QAction("Move selection to Downloads", self)
        move.setShortcut(QKeySequence("Ctrl+Return"))
        move.triggered.connect(self._move_grabbed)
        grab.addAction(move)
        clear = QAction("Clear LinkGrabber", self)
        clear.triggered.connect(self._clear_grabber)
        grab.addAction(clear)

        tools = bar.addMenu("&Tools")
        crawler_rules = QAction("LinkCrawler rules…", self)
        crawler_rules.triggered.connect(self._open_crawler_rules)
        tools.addAction(crawler_rules)
        packagizer = QAction("Packagizer rules…", self)
        packagizer.triggered.connect(self._open_packagizer)
        tools.addAction(packagizer)
        filters = QAction("LinkGrabber filters…", self)
        filters.triggered.connect(self._open_grab_filters)
        tools.addAction(filters)
        tools.addSeparator()
        tools.addAction(self._actions["accounts"])
        tools.addAction(self._actions["scheduler"])
        tools.addAction(self._actions["stats"])
        tools.addSeparator()
        tools.addAction(self._actions["settings"])
        tools.addAction(self._actions["check"])

        help_menu = bar.addMenu("&Help")
        about = QAction(f"About {APP_TITLE}", self)
        about.triggered.connect(self._about)
        help_menu.addAction(about)

    def _build_toolbar(self) -> None:
        toolbar = QToolBar("Main", self)
        toolbar.setObjectName("main-toolbar")
        toolbar.setMovable(False)
        toolbar.setFloatable(False)
        toolbar.setIconSize(QSize(20, 20))
        toolbar.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        for key in ("add", "start", "pause", "stop"):
            toolbar.addAction(self._actions[key])
        toolbar.addSeparator()

        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        toolbar.addWidget(spacer)
        for key in ("remove", "clean", "clean_errors"):
            toolbar.addAction(self._actions[key])
        toolbar.addSeparator()
        for key in ("settings", "accounts", "scheduler", "stats"):
            toolbar.addAction(self._actions[key])
        for key in ("settings", "accounts", "scheduler", "stats", "remove", "clean",
                    "clean_errors"):
            button = toolbar.widgetForAction(self._actions[key])
            if isinstance(button, QToolButton):
                button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)

        # The download selectors sit between Statistics and Clipboard, with a
        # small gap between them and the Statistics button.  Each icon label
        # and spin box share one widget so a wrapped toolbar row keeps them
        # together.
        self._add_toolbar_gap(toolbar)
        self.concurrent_box = QSpinBox()
        self.concurrent_box.setRange(1, 16)
        self.concurrent_box.setValue(int(self.settings.max_concurrent))
        self.concurrent_box.setSuffix(" at once")
        self.concurrent_box.setKeyboardTracking(False)
        self.concurrent_box.setFixedWidth(
            self.concurrent_box.fontMetrics().horizontalAdvance("16 at once") + 42)
        self.concurrent_box.setToolTip("Simultaneous downloads (1-16)")
        self.concurrent_box.setAccessibleName("Simultaneous downloads")
        self.concurrent_box.valueChanged.connect(self._max_concurrent_changed)
        self._add_toolbar_selector(toolbar, "download", "Simultaneous downloads",
                                   self.concurrent_box)

        self._add_toolbar_gap(toolbar)
        self.speed_box = QSpinBox()
        self.speed_box.setRange(0, 1048576)
        self.speed_box.setSingleStep(64)
        self.speed_box.setSuffix(" KiB/s")
        self.speed_box.setSpecialValueText("Unlimited")
        self.speed_box.setValue(self.settings.speed_limit_kib)
        self.speed_box.setKeyboardTracking(False)
        self.speed_box.setFixedWidth(128)
        self.speed_box.valueChanged.connect(self._speed_limit_changed)
        self._add_toolbar_selector(toolbar, "speed",
                                   "Global download speed limit", self.speed_box)

        self._add_toolbar_gap(toolbar)
        self.threads_box = QSpinBox()
        self.threads_box.setRange(1, 99)
        self.threads_box.setValue(int(self.settings.chunks_per_file))
        self.threads_box.setSuffix(" threads")
        self.threads_box.setKeyboardTracking(False)
        self.threads_box.setFixedWidth(
            self.threads_box.fontMetrics().horizontalAdvance("99 threads") + 42)
        self.threads_box.setToolTip("Threads per download (1-99)")
        self.threads_box.setAccessibleName("Threads per download")
        self.threads_box.valueChanged.connect(self._threads_changed)
        self._add_toolbar_selector(toolbar, "threads", "Threads per download",
                                   self.threads_box)

        toolbar.addSeparator()
        self.clipboard_button = QToolButton()
        self.clipboard_button.setDefaultAction(self._actions["clipboard"])
        self.clipboard_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        toolbar.addWidget(self.clipboard_button)
        log_button = QToolButton()
        log_button.setDefaultAction(self._actions["log"])
        log_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        toolbar.addWidget(log_button)
        self.addToolBar(Qt.ToolBarArea.TopToolBarArea, toolbar)
        self.toolbar = toolbar

    def _add_toolbar_gap(self, toolbar: QToolBar) -> None:
        gap = QWidget()
        gap.setObjectName("toolbar-gap")
        gap.setFixedWidth(self.TOOLBAR_GAP)
        toolbar.addWidget(gap)

    def _add_toolbar_selector(self, toolbar: QToolBar, icon_name: str,
                              label_tip: str, box: QSpinBox) -> None:
        container = QWidget()
        container.setObjectName("toolbar-selector")
        layout = QHBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(toolbar.style().pixelMetric(
            QStyle.PixelMetric.PM_ToolBarItemSpacing, None, toolbar))
        label = QLabel()
        label.setPixmap(icon(icon_name, self._colors["dim"], 32).pixmap(18, 18))
        label.setToolTip(label_tip)
        layout.addWidget(label)
        layout.addWidget(box)
        toolbar.addWidget(container)

    # ------------------------------------------------------------------ central
    def _build_central(self) -> None:
        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(False)
        self.tabs.setTabPosition(QTabWidget.TabPosition.North)

        # Downloads page ---------------------------------------------------
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(6, 6, 6, 4)
        layout.setSpacing(6)

        top = QHBoxLayout()
        top.setSpacing(6)
        self.filter = QLineEdit()
        self.filter.setPlaceholderText("Filter downloads…")
        self.filter.setClearButtonEnabled(True)
        self.filter.textChanged.connect(self._filter_changed)
        top.addWidget(self.filter, 1)
        self.auto_retry_button = QPushButton("Auto-retry failed")
        self.auto_retry_button.setProperty("flat", True)
        self.auto_retry_button.setCheckable(True)
        self.auto_retry_button.setChecked(bool(self.settings.auto_retry_failed))
        self.auto_retry_button.setToolTip(
            "Automatically retry failed or errored downloads, including "
            "provider wait limits, and resume from temporary files")
        self.auto_retry_button.toggled.connect(self._auto_retry_toggled)
        top.addWidget(self.auto_retry_button)
        clean = QPushButton("Clean finished")
        clean.setProperty("flat", True)
        clean.clicked.connect(self._clean_finished)
        top.addWidget(clean)
        clean_errors = QPushButton("Clean errors")
        clean_errors.setProperty("flat", True)
        clean_errors.setToolTip("Remove failed downloads and orphaned temp files")
        clean_errors.clicked.connect(self._clean_errors)
        top.addWidget(clean_errors)
        layout.addLayout(top)

        self.tree = DownloadTree(self.manager, self._colors)
        layout.addWidget(self.tree, 1)

        self.details = self._build_details()
        layout.addWidget(self.details)

        self.tabs.addTab(page, icon("download", self._colors["accent"], 32), "Downloads")

        # LinkGrabber page -------------------------------------------------
        self.grabber_page = LinkGrabberPanel(self._colors)
        self.grabber_page.set_views(self.settings.grabber_views)
        self.grabber_page.set_filters(self.settings.grabber_filters)
        self.grabber_page.select_view(self.settings.grabber_view)
        self.tabs.addTab(self.grabber_page, icon("link", self._colors["dim"], 32),
                         "LinkGrabber")
        self.setCentralWidget(self.tabs)

    def _build_details(self) -> QFrame:
        frame = QFrame()
        frame.setProperty("role", "footer")
        frame.setVisible(False)
        layout = QHBoxLayout(frame)
        layout.setContentsMargins(12, 7, 12, 7)
        layout.setSpacing(16)
        self.detail_name = InfoLabel("File", "")
        self.detail_host = InfoLabel("Host", "")
        self.detail_size = InfoLabel("Size", "")
        self.detail_status = InfoLabel("Status", "")
        self.detail_connections = InfoLabel("Connections", "")
        self.detail_path = InfoLabel("Saved to", "")
        for label in (self.detail_name, self.detail_host, self.detail_size,
                      self.detail_status, self.detail_connections, self.detail_path):
            label.setMaximumWidth(420)
            layout.addWidget(label, 1)
        self.detail_open = QPushButton("Open folder")
        self.detail_open.setProperty("flat", True)
        self.detail_open.clicked.connect(self._open_selected_folder)
        layout.addWidget(self.detail_open, 0)
        return frame

    def _build_docks(self) -> None:
        self.log_view = LogView(self._colors)
        dock = QDockWidget("Log", self)
        dock.setObjectName("log-dock")
        dock.setWidget(self.log_view)
        dock.setAllowedAreas(Qt.DockWidgetArea.BottomDockWidgetArea
                             | Qt.DockWidgetArea.RightDockWidgetArea)
        self.addDockWidget(Qt.DockWidgetArea.BottomDockWidgetArea, dock)
        dock.resize(dock.width(), 150)
        self.log_dock = dock
        dock.setVisible(self.actions["log"].isChecked())

        self.captcha_panel = CaptchaPanel(self._colors)
        captcha = QDockWidget("Captcha hand-off", self)
        captcha.setObjectName("captcha-dock")
        captcha.setWidget(self.captcha_panel)
        captcha.setAllowedAreas(Qt.DockWidgetArea.BottomDockWidgetArea
                                | Qt.DockWidgetArea.RightDockWidgetArea)
        self.addDockWidget(Qt.DockWidgetArea.BottomDockWidgetArea, captcha)
        self.tabifyDockWidget(dock, captcha)
        captcha.setVisible(False)
        self.captcha_dock = captcha

    def _build_statusbar(self) -> None:
        bar = QStatusBar()
        self.setStatusBar(bar)
        self.status_main = QLabel("Idle")
        bar.addWidget(self.status_main, 1)
        self.status_clipboard = QLabel("Clipboard: on")
        self.status_clipboard.setProperty("dim", True)
        bar.addPermanentWidget(self.status_clipboard)
        self.graph = SpeedGraph(self.stats, self._colors)
        self.graph.setFixedWidth(190)
        self.graph.setFixedHeight(26)
        bar.addPermanentWidget(self.graph)

    # ------------------------------------------------------------------ tray
    def _setup_tray(self) -> None:
        from PyQt6.QtWidgets import QSystemTrayIcon

        if not self.settings.tray_enabled or not QSystemTrayIcon.isSystemTrayAvailable():
            return
        self._tray = Tray(self._colors, self)
        self._tray.show()
        self._tray.showRequested.connect(self._show_window)
        self._tray.startRequested.connect(self._start_all)
        self._tray.pauseRequested.connect(self._pause_all)
        self._tray.settingsRequested.connect(self._open_settings)
        self._tray.clipboardToggled.connect(self._set_clipboard_monitor)
        self._tray.quitRequested.connect(self._quit)
        self._tray.set_clipboard(self.settings.clipboard_monitor)

    def _teardown_tray(self) -> None:
        if self._tray is not None:
            self._tray.hide()
            self._tray.deleteLater()
            self._tray = None

    def show_window(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _show_window(self) -> None:
        self.show_window()

    # ------------------------------------------------------------------ wiring
    def _connect_signals(self) -> None:
        self.manager.structureChanged.connect(self._on_structure)
        self.manager.linkUpdated.connect(self._on_link_updated)
        self.manager.packageUpdated.connect(self._on_package_updated)
        self.manager.statsChanged.connect(self._on_stats)
        self.manager.logMessage.connect(self._log)
        self.manager.notification.connect(self._notify)
        self.manager.challengeAdded.connect(self._on_challenge_added)
        self.manager.challengesChanged.connect(self._refresh_captchas)
        self.manager.challengeOpened.connect(self._on_challenge_opened)
        self.cleanErrorsPlanned.connect(self._apply_clean_errors)
        self.captcha_dock.installEventFilter(self)
        # Only the window hands challenge URLs to a browser; a headless
        # engine or test manager never launches a browser on its own.  For an
        # hCaptcha challenge the window prefers its embedded WebEngine view;
        # _open_in_browser remains the system-browser fallback.
        self.manager.browser_opener = self._open_handoff_browser

        self.grabber.changed.connect(self._on_grab_changed)
        self.grabber.status.connect(self.grabber_page.set_status)
        self.grabber.finished.connect(self._on_grab_finished)

        self.scheduler.triggered.connect(self._on_scheduled)

        self.tree.contextAction.connect(self._on_tree_action)
        self.tree.urlsDropped.connect(self._analyze)
        self.tree.selectionInfo.connect(self._on_selection)
        self.tree.openItem.connect(self._open_link_file)

        self.grabber_page.addRequested.connect(self._analyze)
        self.grabber_page.pasteRequested.connect(self._paste_clipboard)
        self.grabber_page.moveRequested.connect(self._move_grabbed)
        self.grabber_page.removeRequested.connect(self._remove_grabbed)
        self.grabber_page.clearRequested.connect(self._clear_grabber)
        self.grabber_page.openRequested.connect(self._move_grabbed)
        self.grabber_page.renameLinkRequested.connect(self._rename_grab_link)
        self.grabber_page.qualityRequested.connect(self._choose_grab_quality)
        self.grabber_page.mergeRequested.connect(self._merge_grab_packages)
        self.grabber_page.folderRequested.connect(self._set_grab_folder)
        self.grabber_page.folderClearRequested.connect(self._clear_grab_folder)
        self.grabber_page.viewsChanged.connect(self._save_grab_views)
        self.grabber_page.viewChanged.connect(self._save_grab_view_name)
        self.grabber_page.filtersRequested.connect(self._open_grab_filters)
        self.grabber_page.crawlerRulesRequested.connect(self._open_crawler_rules)

        self.captcha_panel.openRequested.connect(self._open_captcha)
        self.captcha_panel.resumeRequested.connect(self._resume_captcha)
        self.captcha_panel.passwordRequested.connect(self._resume_password)
        self.captcha_panel.skipRequested.connect(self._skip_captcha)

        self._clipboard_source.textAvailable.connect(self._on_clipboard_text)
        QApplication.clipboard().dataChanged.connect(self._clipboard_source.qt_changed)

        select_all = QShortcut(QKeySequence("Ctrl+A"), self.tree)
        select_all.activated.connect(self._select_all)

    # ------------------------------------------------------------------ state
    def _on_structure(self) -> None:
        self.tree.rebuild()
        self._refresh_tabs()

    def _on_link_updated(self, uid: str) -> None:
        self.tree.update_link(uid)

    def _on_package_updated(self, uid: str) -> None:
        self.tree.update_package(uid)

    def _on_stats(self, payload: dict) -> None:
        speed = payload.get("speed", 0.0)
        active = payload.get("active", 0)
        waiting = payload.get("waiting", 0)
        remaining = payload.get("remaining", 0)
        connections = int(payload.get("connections") or 0)
        connection_word = "connection" if connections == 1 else "connections"
        challenges = int(payload.get("challenges") or 0)
        running = payload.get("running", True)
        captcha_note = (f"  ·  {challenges} captcha{'s' if challenges != 1 else ''} waiting"
                        if challenges else "")
        if active:
            text = (f"{format_speed(speed)}  ·  {active} active  ·  {waiting} waiting  ·  "
                    f"{format_size(remaining)} left  ·  {connections} {connection_word}"
                    + captcha_note)
        elif challenges and waiting <= challenges:
            text = f"Waiting for captcha — {challenges} link(s) need the browser"
        elif waiting:
            text = (f"Idle  ·  {waiting} waiting  ·  {format_size(remaining)} left"
                    + ("" if running else "  ·  paused") + captcha_note)
        else:
            text = "Idle — no downloads in the queue"
        self.status_main.setText(text)
        self.graph.update()
        if self._tray is not None:
            self._tray.update_status(speed, active, waiting)

    def _log(self, level: str, message: str) -> None:
        self.log_view.append(level, message)

    def _notify(self, title: str, message: str) -> None:
        self._log("info", f"{title}: {message}")
        if self._tray is not None and self.settings.notify:
            self._tray.notify(title, message)

    def _periodic(self) -> None:
        self._sync_toolbar_controls()
        self._sync_auto_retry_button()
        self.tree.refresh_packages()
        self._refresh_tabs()
        self._clipboard_source.poll()

    def _refresh_tabs(self) -> None:
        links = sum(len(package.links) for package in self.manager.packages)
        self.tabs.setTabText(0, f"Downloads ({links})" if links else "Downloads")
        count = self.grabber.link_count()
        self.tabs.setTabText(1, f"LinkGrabber ({count})" if count else "LinkGrabber")

    def _refresh_all(self) -> None:
        self.tree.rebuild()
        self.grabber_page.rebuild(self.grabber.packages)
        self._refresh_tabs()
        self._refresh_captchas()

    # ------------------------------------------------------------------ toolbar actions
    def _start_all(self) -> None:
        self.manager.start_all()
        self._refresh_tabs()

    def _pause_all(self) -> None:
        self.manager.pause_all()
        self._refresh_tabs()

    def _stop_all(self) -> None:
        self.manager.stop_all()
        self._refresh_tabs()

    def _remove_selected(self, delete_files: bool = False) -> None:
        uids = list(dict.fromkeys(self.tree.selected_link_uids()))
        for package_uid in self.tree.selected_package_uids():
            package = self.manager.find_package(package_uid)
            if package:
                uids.extend(link.uid for link in package.links if link.uid not in uids)
        if not uids:
            self._log("info", "Nothing selected")
            return
        if delete_files:
            answer = QMessageBox.question(
                self, "Delete files",
                f"Remove {len(uids)} link(s) and delete their downloaded files?",
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        self.manager.remove_links(uids, delete_files=delete_files)
        self._log("info", f"Removed {len(uids)} link(s)")

    def _clean_finished(self) -> None:
        removed = self.manager.remove_finished()
        settings_note = f"Cleaned up {removed} finished link(s)"
        self._log("info", settings_note)
        self.statusBar().showMessage(settings_note, 4000)

    def _clean_errors(self) -> None:
        # Busy until the result slot runs, not only while the thread is alive:
        # a finished worker may still wait in the Qt event queue.
        if self._clean_thread is not None:
            self.statusBar().showMessage("Clean errors is already running", 3000)
            return
        request = self.manager.prepare_clean_errors()
        if not request.roots:
            self._apply_clean_errors(request, OrphanSweepPlan())
            return
        # Walking old download roots can be slow; plan the sweep off the UI
        # thread, then delete the planned files here with fresh protection.
        def work() -> None:
            try:
                sweep = plan_orphan_temp_sweep(request.roots, request.protected)
            except Exception:
                log.exception("orphan sweep planning failed")
                sweep = OrphanSweepPlan()
            try:
                self.cleanErrorsPlanned.emit(request, sweep)
            except RuntimeError:
                pass  # the window closed while the sweep was running
        thread = threading.Thread(target=work, name="clean-errors-sweep",
                                  daemon=True)
        self._clean_thread = thread
        thread.start()

    def _apply_clean_errors(self, request, sweep) -> None:
        self._clean_thread = None
        report = self.manager.apply_clean_errors(request, sweep)
        note = (f"Cleaned up {report.failed_links} error download(s) and "
                f"{report.orphan_files} orphaned temp file(s)")
        self._log("info", note)
        for leftover in report.remaining:
            self._log("warning", f"Could not remove stale temp file: {leftover}")
        if report.remaining:
            note += f"; {len(report.remaining)} stale file(s) remain"
        self.statusBar().showMessage(note, 4000)

    def _select_all(self) -> None:
        self.tree.select_all_links()

    def _filter_changed(self, text: str) -> None:
        self.tree.set_filter(text)

    def _speed_limit_changed(self, value: int) -> None:
        self.settings.speed_limit_kib = int(value)
        self.settings.speed_limit_enabled = int(value) > 0
        self.manager.apply_speed_limit()
        save_settings(self.settings)
        self._log("info", "Speed limit: " + (f"{value} KiB/s" if value else "unlimited"))

    def _max_concurrent_changed(self, value: int) -> None:
        self.settings.max_concurrent = int(value)
        save_settings(self.settings)
        self._log("info", f"Simultaneous downloads: {value}")

    def _threads_changed(self, value: int) -> None:
        self.settings.chunks_per_file = int(value)
        save_settings(self.settings)
        self._log("info", f"Threads per download: {value}")

    def _auto_retry_toggled(self, checked: bool) -> None:
        count = self.manager.set_auto_retry_enabled(bool(checked))
        save_settings(self.settings)
        if checked:
            self._log("info", "Automatic retry of failed downloads: on")
            if count:
                self.statusBar().showMessage(
                    f"Automatic retry on; {count} failed download(s) queued", 4000)
        else:
            self._log("info", "Automatic retry of failed downloads: off")
            if count:
                self.statusBar().showMessage(
                    f"Automatic retry off; {count} retry wait(s) cancelled", 4000)

    def _toggle_clipboard(self) -> None:
        self._set_clipboard_monitor(self.actions["clipboard"].isChecked())

    def _set_clipboard_monitor(self, enabled: bool) -> None:
        self.settings.clipboard_monitor = bool(enabled)
        self._clipboard_source.set_enabled(bool(enabled))
        self.actions["clipboard"].blockSignals(True)
        self.actions["clipboard"].setChecked(bool(enabled))
        self.actions["clipboard"].blockSignals(False)
        self.status_clipboard.setText("Clipboard: on" if enabled else "Clipboard: off")
        if self._tray is not None:
            self._tray.set_clipboard(bool(enabled))
        save_settings(self.settings)
        self._log("info", f"Clipboard monitor {'enabled' if enabled else 'disabled'}")

    def _apply_log_visibility(self) -> None:
        self.log_dock.setVisible(self.actions["log"].isChecked())

    # ------------------------------------------------------------------ grabber
    def _focus_add(self) -> None:
        self.tabs.setCurrentWidget(self.grabber_page)
        self.grabber_page.focus_input()

    def _analyze(self, urls: list[str], focus: bool = True) -> None:
        clean = [url for url in urls if url and url.strip()]
        if not clean:
            return
        if focus:
            self.tabs.setCurrentWidget(self.grabber_page)
        self.grabber.add_urls(clean)
        self._log("info", f"Checking {len(clean)} link(s)…")
        self.grabber_page.set_busy(True)

    def _request_manual_clipboard(self, callback) -> None:
        # An explicit Analyze owns the clipboard read.  A background read that
        # is already in flight can emit its (possibly forced) result before the
        # manual callback; suppress that emission so Analyze runs once.
        self._manual_clipboard_pending = True
        try:
            self._clipboard_source.request_text(callback)
        except Exception:
            self._manual_clipboard_pending = False
            raise

    def _analyze_clipboard(self) -> None:
        self._request_manual_clipboard(self._analyze_clipboard_text)

    def _analyze_clipboard_text(self, text: str) -> None:
        # The source records this text as consumed, so a late Klipper signal
        # for the same contents cannot become a second automatic grab.
        self._manual_clipboard_pending = False
        self._clipboard_ready = True
        urls = extract_urls_from_text(text)[:100]
        if urls:
            self._analyze(urls)
        else:
            self.statusBar().showMessage("No links found on the clipboard", 3000)

    def _paste_clipboard(self) -> None:
        self._clipboard_source.request_text(self._paste_clipboard_text)

    def _paste_clipboard_text(self, text: str) -> None:
        if text:
            self.grabber_page.insert_text(text)

    def _on_clipboard_text(self, text: str) -> None:
        if self._manual_clipboard_pending:
            # The manual callback will handle the authoritative result.
            return
        if not self._clipboard_ready:
            self._clipboard_ready = True
            return
        self._consider_clipboard(text)

    def _consider_clipboard(self, text: str) -> None:
        if not text or len(text) > 200_000:
            return
        urls = extract_urls_from_text(text)[:50]
        if not urls:
            return
        # Grabbing from the clipboard must not yank the user away from the
        # download list; the tab badge and the tray note are enough.
        self._analyze(urls, focus=False)
        if self._tray is not None:
            self._tray.notify("LinkGrabber", f"{len(urls)} link(s) copied from the clipboard")

    # ------------------------------------------------------------------ folder watch
    def _folder_watch_known(self) -> set[str]:
        return (self.grabber.urls()
                | self.manager.urls_in_queue()
                | self._folder_watch_queue.pending_urls())

    def _apply_folder_watch(self) -> None:
        before = self._folder_watch.folder
        error = self._folder_watch.set_folder(self.settings.folder_watch_dir)
        after = self._folder_watch.folder
        if error:
            if after != before:
                self._folder_watch_queue.clear()
            self._log("warning", error)
            return
        if after == before:
            return
        self._folder_watch_queue.clear()
        if after:
            self._log("info", f"FolderWatch: watching {after}")
        else:
            self._log("info", "FolderWatch: off")

    def _on_grab_changed(self) -> None:
        self.grabber_page.rebuild(self.grabber.packages)
        self.grabber_page.set_busy(self.grabber.busy)
        self._refresh_tabs()

    def _on_grab_finished(self, count: int) -> None:
        # ``finished`` is emitted before the grabber's final ``changed`` rebuild,
        # so apply the permanent filters to this result before an automatic move
        # reads them; otherwise a hidden link can slip into Downloads.
        self.grabber_page.rebuild(self.grabber.packages)
        self.grabber_page.set_busy(False)
        self._refresh_tabs()
        added = set(self.grabber.last_added_uids)
        # Auto-move only what this analysis produced, and do not pull the user
        # away from whatever they were doing.  _move_grabbed applies
        # AutoMovePolicy at the enforcement boundary so no automatic caller can
        # bypass the allowlist or a permanent filter.
        if count and added and self.settings.clipboard_auto_start:
            self._move_grabbed(added, focus=False, automatic=True)
        self._folder_watch_queue.finish()

    def _move_grabbed(self, uids: set[str] | None = None, focus: bool = True,
                      automatic: bool = False) -> None:
        if automatic:
            # Single enforcement point for automatic moves: allowlist and
            # permanent filters are both decided by AutoMovePolicy.  In
            # particular, Show filtered cannot widen this set.
            policy = AutoMovePolicy.from_setting(
                self.settings.auto_move_extensions,
                invalid=self.settings.auto_move_extensions_invalid)
            uids = policy.eligible(
                uids or (), self.grabber.packages,
                excluded_uids=self.grabber_page.filtered_uids())
        else:
            if uids is None:
                uids = self.grabber_page.selected_uids()
                if not uids:
                    # Move what the current view/filter shows, not links hidden
                    # by a permanent filter or an active display view.
                    uids = self.grabber_page.visible_uids()
            # Manual moves can use Show filtered to restore a hidden row.
            uids = self.grabber_page.movable_uids(uids)
        if not uids:
            return
        added_total = 0
        new_uids: list[str] = []
        for package, links in self.grabber.packages_for(uids):
            groups: dict[str, list] = {}
            for link in links:
                groups.setdefault(package.effective_folder(link), []).append(link)
            for folder, group in groups.items():
                items = [{
                    "url": link.url,
                    "name": link.name,
                    "size": link.size,
                    "host": link.host,
                    "engine": link.engine,
                    "comment": link.comment,
                    "referer": link.referer,
                    "meta": link.meta,
                } for link in group]
                _package, added, added_uids = self.manager.add_from_grab(
                    package.name, items, folder=folder, comment=package.comment)
                added_total += added
                new_uids.extend(added_uids)
        self.grabber.remove_links(uids)
        self.grabber_page.rebuild(self.grabber.packages)
        if focus:
            self.tabs.setCurrentIndex(0)
        self._refresh_tabs()
        if added_total:
            self._log("info", f"Moved {added_total} link(s) to Downloads")
        if new_uids and self.settings.auto_start:
            self.manager.start_links(new_uids)

    def _remove_grabbed(self, uids: set[str]) -> None:
        if not uids:
            return
        self.grabber.remove_links(uids)
        # Re-copying a manually removed link must add it again.
        self._clipboard_source.rearm()
        self.grabber_page.rebuild(self.grabber.packages)
        self._refresh_tabs()

    def _rename_grab_link(self, uid: str) -> None:
        found = self.grabber.find_link(uid)
        if found is None:
            return
        _package, link = found
        name = _ask_name(self, "Rename file", "File name:", link.display_name)
        if name:
            self.grabber.rename_link(uid, name)

    def _prompt_quality(self, link) -> dict | None:
        """Open the quality picker for one link, or explain why it cannot."""
        media = link.meta.get("media")
        formats = media.get("formats") if isinstance(media, dict) else None
        if not isinstance(formats, list) or not any(
                not row.get("audio_only") for row in formats
                if isinstance(row, dict)):
            QMessageBox.information(
                self, "Select quality",
                "This link has no separate quality list; yt-dlp will download "
                "the best quality it offers.")
            return None
        dialog = QualityDialog(link.display_name, formats,
                               current=link.meta.get("quality"), parent=self)
        if dialog.exec() != dialog.DialogCode.Accepted:
            return None
        return dialog.choice()

    def _choose_grab_quality(self, uid: str) -> None:
        found = self.grabber.find_link(uid)
        if found is None:
            return
        _package, link = found
        choice = self._prompt_quality(link)
        if choice is None:
            return
        if self.grabber.set_quality(uid, choice):
            self._log("info", f"{link.display_name}: quality {choice['label']}")

    def _choose_quality(self, uid: str) -> None:
        """Pick a quality for a queued link that already sits in Downloads."""
        found = self.manager.lookup(uid)
        if found is None:
            return
        _package, link = found
        choice = self._prompt_quality(link)
        if choice is None:
            return
        if self.manager.set_quality(uid, choice):
            self._log("info", f"{link.display_name}: quality {choice['label']}")
        else:
            self.statusBar().showMessage(
                "Quality can only change before download data is written", 5000)

    def _merge_grab_packages(self, keys: list[str]) -> None:
        merged = self.grabber.merge_packages(keys)
        if merged:
            self._log("info", f"Merged {merged} package(s)")
        elif self.grabber.last_merge_error:
            QMessageBox.warning(self, "Merge packages", self.grabber.last_merge_error)

    def _set_grab_folder(self, keys: list[str],
                         uids: list[str] | None = None) -> None:
        uids = list(uids or [])
        current = ""
        for package in self.grabber.packages:
            if package.key not in keys:
                continue
            if package.folder:
                current = package.folder
                break
            current = next((link.folder for link in package.links if link.folder), "")
            if current:
                break
        if not current:
            for uid in uids:
                found = self.grabber.find_link(uid)
                if found is not None:
                    current = found[0].effective_folder(found[1])
                    if current:
                        break
        path = QFileDialog.getExistingDirectory(
            self, "Download folder", current or self.settings.download_dir)
        if path:
            self.grabber.set_selection_folder(keys, uids, path)

    def _clear_grab_folder(self, keys: list[str],
                           uids: list[str] | None = None) -> None:
        self.grabber.set_selection_folder(keys, list(uids or []), "")

    def _save_grab_views(self, views: list) -> None:
        self.settings.grabber_views = [dict(view) for view in views
                                       if isinstance(view, dict)]
        save_settings(self.settings)

    def _open_grab_filters(self) -> None:
        dialog = FiltersDialog(self.settings.grabber_filters, self)
        if dialog.exec() != dialog.DialogCode.Accepted:
            return
        self.settings.grabber_filters = dialog.filters()
        save_settings(self.settings)
        self.grabber_page.set_filters(self.settings.grabber_filters)
        self._log("info", f"LinkGrabber filters saved ({len(self.settings.grabber_filters)})")

    def _save_grab_view_name(self, name: str) -> None:
        self.settings.grabber_view = name or ""
        save_settings(self.settings)

    def _clear_grabber(self) -> None:
        self.grabber.clear()
        # Copying the same links again after a manual clear must fill the
        # LinkGrabber; polling the untouched clipboard must stay quiet.
        self._clipboard_source.rearm()
        self.grabber_page.rebuild([])
        self._refresh_tabs()

    # ------------------------------------------------------------------ tree actions
    def _on_tree_action(self, action: str, uids: list[str]) -> None:
        if not uids and action not in ("remove", "remove_files"):
            return
        if action == "start":
            self.manager.start_links(uids)
        elif action == "pause":
            self.manager.pause_links(uids)
        elif action == "stop":
            self.manager.stop_links(uids)
        elif action == "force":
            self.manager.force_start(uids)
        elif action == "remove":
            self._remove_selected()
        elif action == "remove_files":
            self._remove_selected(delete_files=True)
        elif action == "copy_url":
            for uid in uids:
                found = self.manager.lookup(uid)
                if found:
                    # Record it before the Qt signal fires so the clipboard
                    # monitor does not re-grab the app's own copy.
                    self._clipboard_source.consume(found[1].url)
                    QApplication.clipboard().setText(found[1].url)
                    self.statusBar().showMessage("URL copied", 2000)
                    break
        elif action == "open_browser":
            for uid in uids:
                found = self.manager.lookup(uid)
                if found:
                    self._open_external(found[1].url, "the link")
                    break
        elif action == "open_captcha":
            self._open_captcha(uids[0])
        elif action == "open_file":
            self._open_link_file(uids[0])
        elif action == "extract_now":
            self.manager.extract_now(uids)
        elif action == "open_folder":
            self._open_folder_for(uids[0])
        elif action == "rename_package":
            self._rename_package(uids[0])
        elif action == "rename_file":
            self._rename_file(uids[0])
        elif action == "quality":
            self._choose_quality(uids[0])
        elif action == "change_location":
            self._change_link_location(uids)

    def _rename_package(self, package_uid: str) -> None:
        package = self.manager.find_package(package_uid)
        if package is None:
            return
        name = _ask_name(self, "Rename package", "Package name:", package.name)
        if name:
            self.manager.rename_package(package_uid, name)

    def _rename_file(self, uid: str) -> None:
        found = self.manager.lookup(uid)
        if found is None:
            return
        link = found[1]
        name = _ask_name(self, "Rename file", "File name:", link.display_name)
        if not name or name == link.display_name:
            return
        if not self.manager.rename_link(uid, name):
            self.statusBar().showMessage(
                "Rename is only available before download data is written", 5000)

    def _change_link_location(self, uids: list[str]) -> None:
        start = str(Path(self.settings.download_dir))
        for uid in uids:
            found = self.manager.lookup(uid)
            if found and found[1].path:
                start = str(Path(found[1].path).parent)
                break
        chosen = QFileDialog.getExistingDirectory(
            self, "Change download location", start)
        if not chosen:
            return
        moved = self.manager.change_link_location(uids, chosen)
        if moved:
            self.statusBar().showMessage(
                f"Moving {moved} unfinished download(s) to {chosen}", 4000)
        else:
            self.statusBar().showMessage(
                "No unfinished download changed location", 4000)

    def _on_selection(self, info: dict) -> None:
        count = int(info.get("count") or 0)
        if not count:
            self.details.setVisible(False)
            return
        self.details.setVisible(True)
        connections = int(info.get("connections") or 0)
        if count == 1:
            self.detail_name.set_value(str(info.get("name") or "—"))
            self.detail_host.set_value(str(info.get("host") or "—"))
            self.detail_size.set_value(
                f"{format_size(info.get('completed') or 0)} / {format_size(info.get('size') or 0)}")
            state = str(info.get("state") or "")
            error = str(info.get("error") or "")
            self.detail_status.set_value(state + (f" — {error}" if error else ""))
            self.detail_connections.set_value(str(connections) if connections else "")
            self.detail_path.set_value(str(info.get("path") or "—"))
            self.detail_open.setEnabled(True)
        else:
            self.detail_name.set_value(f"{count} files selected")
            self.detail_host.set_value(f"{format_size(info.get('size') or 0)} total")
            self.detail_size.set_value(
                f"{format_size(info.get('remaining') or 0)} remaining")
            speed = info.get("speed") or 0
            remaining = info.get("remaining") or 0
            if speed:
                self.detail_status.set_value(
                    f"{format_speed(speed)} — {format_size(remaining)} left")
            elif remaining:
                self.detail_status.set_value(f"{format_size(remaining)} left")
            else:
                self.detail_status.set_value("Complete")
            self.detail_connections.set_value(str(connections) if connections else "")
            self.detail_path.set_value("")
            self.detail_open.setEnabled(False)

    def _open_link_file(self, uid: str) -> None:
        found = self.manager.lookup(uid)
        if not found:
            return
        path = Path(found[1].path)
        if path.exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))
        else:
            self.statusBar().showMessage("File is not on disk yet", 3000)

    def _open_folder_for(self, uid: str) -> None:
        found = self.manager.lookup(uid)
        if not found:
            return
        path = Path(found[1].path)
        folder = path.parent if path.parent.exists() else Path(self.settings.download_dir)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def _open_selected_folder(self) -> None:
        uids = self.tree.selected_link_uids()
        if uids:
            self._open_folder_for(uids[0])
        else:
            self._open_download_dir()

    def _open_download_dir(self) -> None:
        folder = Path(self.settings.download_dir)
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.statusBar().showMessage(f"Cannot create {folder}: {exc}", 5000)
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    # ------------------------------------------------------------------ captcha
    def _open_in_browser(self, url: str) -> bool:
        """Hand a challenge URL to the desktop browser (fallback path)."""
        return self._open_external(url, "the captcha")

    def _open_handoff_browser(self, url: str) -> bool:
        """Manager opener: embed hCaptcha in JDLite, else use the desktop."""
        entries = [entry for entry in self.manager.captcha_queue()
                   if entry.kind != "password" and entry.url == url
                   and entry.provider == "hCaptcha"]
        if self._pending_challenge_uid:
            exact = [entry for entry in entries
                     if entry.uid == self._pending_challenge_uid]
            if exact:
                entries = exact
        entry = next((item for item in entries
                      if item.uid in self._challenge_browsers), None)
        if entry is None and entries:
            entry = entries[0]
        if entry is not None and self._open_embedded_challenge(entry.uid, entry.url):
            return True
        return self._open_in_browser(url)

    def _open_embedded_challenge(self, uid: str, url: str) -> bool:
        """Open (or raise) the embedded hCaptcha dialog for *uid*."""
        existing = self._challenge_browsers.get(uid)
        if existing is not None:
            existing.show()
            existing.raise_()
            existing.activateWindow()
            return True
        available, reason = webengine_status(self.settings.proxy)
        if not available:
            self._log("info", "Embedded browser unavailable "
                              f"({reason}); using the system browser for the hCaptcha hand-off")
            return False
        try:
            dialog = BrowserChallengeDialog(
                uid, url, user_agent=self.settings.user_agent,
                proxy=self.settings.proxy, parent=self)
        except Exception as exc:  # missing library/display must not block the queue
            log.warning("embedded browser dialog failed: %s", exc)
            self._log("warning", "Embedded browser could not start "
                                 f"({exc}); using the system browser")
            return False
        dialog.captured.connect(self._on_browser_captured)
        dialog.fallbackRequested.connect(self._fallback_to_system_browser)
        dialog.finished.connect(
            lambda _result, target=uid: self._forget_browser_dialog(target))
        self._challenge_browsers[uid] = dialog
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()
        self._log("info", "Opened the hCaptcha challenge in JDLite's embedded browser")
        return True

    def _forget_browser_dialog(self, uid: str) -> None:
        dialog = self._challenge_browsers.pop(uid, None)
        if dialog is not None:
            dialog.deleteLater()

    def _prune_browser_dialogs(self) -> None:
        active = {entry.uid for entry in self.manager.captcha_queue()}
        for uid in list(self._challenge_browsers):
            if uid in active:
                continue
            dialog = self._challenge_browsers.pop(uid, None)
            if dialog is not None:
                dialog.reject()
                dialog.deleteLater()

    def _on_browser_captured(self, uid: str, session: str) -> None:
        self._resume_captcha(uid, session)
        dialog = self._challenge_browsers.get(uid)
        if dialog is not None:
            dialog.accept()

    def _fallback_to_system_browser(self, uid: str) -> None:
        entry = self._handoff_entry(uid)
        dialog = self._challenge_browsers.pop(uid, None)
        if dialog is not None:
            dialog.reject()
            dialog.deleteLater()
        if entry is None:
            return
        opened = self._open_in_browser(entry.url)
        if opened:
            self.captcha_panel.set_message(
                "System browser opened — solve the hCaptcha there, then paste "
                "the cookies and/or h-captcha-response token.")
        else:
            self.captcha_panel.set_message(
                "Could not open a browser. Open the link shown above yourself, "
                "then paste the cookies or response token.", error=True)

    def _open_external(self, url: str, description: str) -> bool:
        """Open a URL and show a visible reason when the desktop cannot.

        QDesktopServices reports whether it started a desktop launcher.  A
        browser that starts and then exits cannot be observed from here.
        """
        try:
            opened = bool(QDesktopServices.openUrl(QUrl(url)))
        except Exception as exc:  # a missing desktop integration must not break
            log.warning("could not open %s in the browser: %s", description, exc)
            opened = False
        if not opened:
            shown = url if len(url) <= 120 else url[:117] + "..."
            message = (f"Could not open {description} in the browser. "
                       f"Open it yourself: {shown}")
            self._log("warning", message)
            self.statusBar().showMessage(message, 12000)
        return opened

    def _toggle_captcha_dock(self) -> None:
        checked = self.actions["captchas"].isChecked()
        self._captcha_pinned = checked
        self.captcha_dock.setVisible(checked)
        if checked:
            self.captcha_dock.raise_()

    def _handoff_entry(self, uid: str):
        return next((entry for entry in self.manager.captcha_queue()
                     if entry.uid == uid), None)

    def _refresh_captchas(self, show: bool = False) -> None:
        entries = self.manager.captcha_queue()
        self.captcha_panel.set_challenges(entries)
        if self._challenge_browsers:
            QTimer.singleShot(0, self._prune_browser_dialogs)
        count = len(entries)
        # isVisible() is false whenever the whole window is hidden to the
        # tray; use the dock's own hidden flag for its logical state.
        dock_present = not self.captcha_dock.isHidden()
        if count and (show or dock_present):
            self.captcha_dock.setVisible(True)
            self.captcha_dock.raise_()
        elif not count and not self._captcha_pinned:
            self.captcha_dock.setVisible(False)
        self._sync_captcha_action()

    def _sync_captcha_action(self) -> None:
        """Keep the checkable menu item truthful for the dock's state."""
        count = len(self.manager.captcha_queue())
        action = self.actions.get("captchas")
        if action is None:
            return
        action.blockSignals(True)
        action.setText(f"Hand-off ({count})" if count else "Hand-off")
        action.setChecked(self._captcha_pinned
                          or not self.captcha_dock.isHidden())
        action.blockSignals(False)

    def _on_challenge_added(self, uid: str) -> None:
        self._refresh_captchas(show=True)
        found = self.manager.lookup(uid)
        name = found[1].display_name if found else "A download"
        entry = self._handoff_entry(uid)
        if entry is not None and entry.kind == "password":
            self._log("info", f"{name}: file password required")
            self.statusBar().showMessage(
                f"{name}: enter the file password in the hand-off panel", 8000)
            return
        self._log("info", f"{name}: captcha required")
        self.statusBar().showMessage(
            f"{name}: solve the captcha in the browser, then paste the cookies "
            "or token",
            8000)

    def _on_challenge_opened(self, uid: str) -> None:
        """Follow the entry the browser actually opened, whether auto or row."""
        self.captcha_dock.setVisible(True)
        self.captcha_dock.raise_()
        self.captcha_panel.select_challenge(uid)
        self._sync_captcha_action()
        if uid in self._challenge_browsers:
            self.captcha_panel.set_message(
                "The JDLite browser window is open — tick the hCaptcha "
                "checkbox there; the token and cookies are captured "
                "automatically.")
            self.statusBar().showMessage(
                "hCaptcha open — tick the checkbox in the JDLite browser window",
                8000)
        else:
            entry = self._handoff_entry(uid)
            if entry is not None and entry.kind != "password":
                self.captcha_panel.set_message(
                    "Browser opened — solve the challenge, then paste the "
                    "cookies and/or response token.")

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        """Treat a real dock close as unpinning, not a tab switch."""
        if obj is self.captcha_dock and event.type() == QEvent.Type.Close:
            self._captcha_pinned = False
            action = self.actions.get("captchas")
            if action is not None:
                action.blockSignals(True)
                action.setChecked(False)
                action.blockSignals(False)
        return super().eventFilter(obj, event)

    def _open_captcha(self, uid: str) -> None:
        self.captcha_dock.setVisible(True)
        self.captcha_dock.raise_()
        self._pending_challenge_uid = uid
        try:
            opened = self.manager.open_challenge(uid)
        finally:
            self._pending_challenge_uid = ""
        # The queue refresh preserves the old selection; follow the entry this
        # action targeted so a later Import & resume cannot hit another link.
        self.captcha_panel.select_challenge(uid)
        self._sync_captcha_action()
        entry = self._handoff_entry(uid)
        if opened and uid in self._challenge_browsers:
            self.captcha_panel.set_message(
                "The JDLite browser window is open — tick the hCaptcha "
                "checkbox there; the token and cookies are captured "
                "automatically.")
        elif opened and entry is not None and entry.kind == "password":
            self.captcha_panel.set_message(
                "Browser opened — enter the file password in the panel.")
        elif opened:
            self.captcha_panel.set_message(
                "Browser opened — solve the challenge, then paste the cookies "
                "and/or response token.")
        else:
            self.captcha_panel.set_message(
                "Could not open a browser. Open the link shown above yourself, "
                "then paste the cookies or response token.", error=True)

    def _resume_captcha(self, uid: str, session: str) -> bool:
        error = self.manager.resume_challenge(uid, session)
        if error:
            self.captcha_panel.set_message(error, error=True)
            return False
        found = self.manager.lookup(uid)
        name = found[1].display_name if found else "download"
        self.captcha_panel.clear_session()
        self.captcha_panel.clear_token()
        self.captcha_panel.set_message("")
        self.statusBar().showMessage(f"Hand-off imported — resuming {name}", 6000)
        return True

    def _resume_password(self, uid: str, password: str) -> None:
        error = self.manager.resume_password(uid, password)
        if error:
            self.captcha_panel.set_message(error, error=True)
            return
        found = self.manager.lookup(uid)
        name = found[1].display_name if found else "download"
        self.captcha_panel.clear_password()
        self.captcha_panel.set_message("")
        self.statusBar().showMessage(f"Password entered — resuming {name}", 6000)

    def _skip_captcha(self, uid: str) -> None:
        found = self.manager.lookup(uid)
        name = found[1].display_name if found else "download"
        entry = self._handoff_entry(uid)
        password = entry is not None and entry.kind == "password"
        if self.manager.skip_challenge(uid):
            self.statusBar().showMessage(
                f"Password prompt skipped for {name}" if password
                else f"Captcha skipped for {name}", 5000)

    # ------------------------------------------------------------------ dialogs
    def _open_settings(self) -> None:
        dialog = SettingsDialog(self.settings, self._colors, self)
        if dialog.exec() != dialog.DialogCode.Accepted:
            return
        known = {field.name for field in fields(self.settings)}
        for key, value in dialog.updated.__dict__.items():
            if key in known:
                setattr(self.settings, key, value)
        save_settings(self.settings)
        self.manager.apply_speed_limit()
        self.manager.sync_download_dir()
        self._apply_settings_to_ui()
        if getattr(dialog.updated, "reset_layout_requested", False):
            self._reset_layout()
        callback = self.on_settings_saved
        if callback is not None:
            try:
                callback()
            except Exception:
                log.warning("settings-saved callback failed", exc_info=True)
        self._log("info", "Settings saved")

    def _sync_toolbar_controls(self) -> None:
        """Keep the toolbar selectors equal to the current settings."""
        concurrent = int(self.settings.max_concurrent)
        if self.concurrent_box.value() != concurrent:
            self.concurrent_box.blockSignals(True)
            self.concurrent_box.setValue(concurrent)
            self.concurrent_box.blockSignals(False)
        speed = (self.settings.speed_limit_kib
                 if self.settings.speed_limit_enabled else 0)
        if self.speed_box.value() != speed:
            self.speed_box.blockSignals(True)
            self.speed_box.setValue(speed)
            self.speed_box.blockSignals(False)
        self.speed_box.setToolTip(
            "Global speed limit" if self.settings.speed_limit_enabled
            else "No global speed limit (set a value to enable one)")
        threads = int(self.settings.chunks_per_file)
        if self.threads_box.value() != threads:
            self.threads_box.blockSignals(True)
            self.threads_box.setValue(threads)
            self.threads_box.blockSignals(False)

    def _sync_auto_retry_button(self) -> None:
        enabled = bool(self.settings.auto_retry_failed)
        if self.auto_retry_button.isChecked() != enabled:
            self.auto_retry_button.blockSignals(True)
            self.auto_retry_button.setChecked(enabled)
            self.auto_retry_button.blockSignals(False)

    def _apply_settings_to_ui(self) -> None:
        self._sync_toolbar_controls()
        self._sync_auto_retry_button()
        editor = self.speed_box.lineEdit()
        if editor is not None:
            editor.deselect()  # do not start up with the value highlighted
        threads_editor = self.threads_box.lineEdit()
        if threads_editor is not None:
            threads_editor.deselect()
        self.actions["clipboard"].blockSignals(True)
        self.actions["clipboard"].setChecked(self.settings.clipboard_monitor)
        self.actions["clipboard"].blockSignals(False)
        self.status_clipboard.setText(
            "Clipboard: on" if self.settings.clipboard_monitor else "Clipboard: off")
        if self.settings.tray_enabled and self._tray is None:
            self._setup_tray()
        elif not self.settings.tray_enabled and self._tray is not None:
            self._teardown_tray()
        self._apply_folder_watch()
        self._apply_theme()

    def _apply_theme(self) -> None:
        app = QApplication.instance()
        if app is None:
            return
        colors = apply_theme(app, self.settings.theme)
        if colors == self._colors:
            return
        self._colors = colors
        clear_cache()
        for key, icon_name in self._action_icons.items():
            self._actions[key].setIcon(icon(icon_name, colors["text"], 32))
        self.tree.set_colors(colors)
        self.grabber_page.set_colors(colors)
        self.captcha_panel.set_colors(colors)
        self.log_view.set_colors(colors)
        self.graph.set_colors(colors)
        self.grabber_page.rebuild(self.grabber.packages)

    def _open_accounts(self) -> None:
        AccountsDialog(self.accounts, self).exec()

    def _open_crawler_rules(self) -> None:
        dialog = CrawlerRulesDialog(self.settings.crawler_rules, self)
        if dialog.exec() != dialog.DialogCode.Accepted:
            return
        self.settings.crawler_rules = dialog.rules()
        save_settings(self.settings)
        self._log("info", f"LinkCrawler rules saved ({len(self.settings.crawler_rules)}); "
                          "they apply to new links")

    def _open_packagizer(self) -> None:
        dialog = PackagizerDialog(self.settings.packagizer_rules, self)
        if dialog.exec() != dialog.DialogCode.Accepted:
            return
        self.settings.packagizer_rules = dialog.rules()
        save_settings(self.settings)
        self._log("info", f"Packagizer rules saved ({len(self.settings.packagizer_rules)})")

    def _open_scheduler(self) -> None:
        SchedulerDialog(self.scheduler, self).exec()

    def _open_stats(self) -> None:
        StatsDialog(self.stats, self._colors, self).exec()

    def _about(self) -> None:
        QMessageBox.about(self, f"About {APP_TITLE}", about_html())

    def _show_system_check(self) -> None:
        from ..app import environment_report

        QMessageBox.information(self, "System check", environment_report(self.settings))

    def _pick_container(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Add container file", "", CONTAINER_FILE_FILTER)
        if path:
            self._analyze([path])

    # ------------------------------------------------------------------ scheduler
    def _on_scheduled(self, action: str) -> None:
        self._log("info", f"Scheduler: {action}")
        if action == "start":
            self._start_all()
        elif action == "stop":
            self._stop_all()
        elif action == "pause":
            self._pause_all()
        elif action in ("speedlimit_on", "speedlimit_off"):
            enabled = action == "speedlimit_on"
            self.settings.speed_limit_enabled = enabled
            self._apply_settings_to_ui()
            self.manager.apply_speed_limit()
        elif action in ("clipboard_on", "clipboard_off"):
            self._set_clipboard_monitor(action == "clipboard_on")
        elif action == "quit":
            self._quit()

    # ------------------------------------------------------------------ startup
    def _startup_messages(self) -> None:
        # Whatever is already on the clipboard at start-up is old news.
        self._clipboard_ready = False
        self._clipboard_source.request_text(
            self._on_startup_clipboard, allow_qt=False)
        self._log("info", f"{APP_TITLE} {APP_VERSION} started")
        self._log("info", f"Downloads: {self.settings.download_dir}")
        missing = missing_tool_packages()
        if missing:
            self._log("warning", "Optional archive helpers missing: " + ", ".join(missing)
                      + "  (install: sudo pacman -S " + " ".join(missing) + ")")
        if not find_ytdlp(self.settings.ytdlp_path):
            self._log("warning", "yt-dlp not found — media sites (YouTube, Vimeo, …) unavailable")
        if not self.accounts.secrets.available:
            self._log("warning", "secret-tool not found — account passwords are stored obfuscated")
        pending = self.manager.pending_count()
        if pending:
            self._log("info", f"{pending} download(s) restored from the last session")
        challenges = len(self.manager.captcha_queue())
        if challenges:
            self._log("info",
                      f"{challenges} captcha(s) restored from the last session")
            self._refresh_captchas(show=True)
        else:
            self._refresh_captchas()

    def _on_startup_clipboard(self, _text: str) -> None:
        # The source owns the text.  The window only needs to know that the
        # baseline is established, so early emissions are not analyzed.
        self._clipboard_ready = True

    # ------------------------------------------------------------------ UI state
    def _ui_path(self) -> Path:
        return config_dir() / UI_FILE

    def _restore_ui(self) -> None:
        data = read_json(self._ui_path(), {})
        if not isinstance(data, dict):
            return
        try:
            if data.get("geometry"):
                self.restoreGeometry(QByteArray.fromBase64(data["geometry"].encode()))
            if data.get("window_state"):
                self.restoreState(QByteArray.fromBase64(data["window_state"].encode()))
            if (data.get("header")
                    and data.get("column_layout_version") == COLUMN_LAYOUT_VERSION):
                self.tree.header().restoreState(
                    QByteArray.fromBase64(data["header"].encode()))
            if isinstance(data.get("tab"), int):
                self.tabs.setCurrentIndex(max(0, min(1, data["tab"])))
            if isinstance(data.get("log_visible"), bool):
                self.log_dock.setVisible(data["log_visible"])
                self.actions["log"].setChecked(data["log_visible"])
            if isinstance(data.get("filter"), str):
                self.filter.setText(data["filter"])
        except (ValueError, TypeError):
            log.debug("could not restore the window layout", exc_info=True)

    def _save_ui(self) -> None:
        data = {
            "geometry": bytes(self.saveGeometry().toBase64()).decode(),
            "window_state": bytes(self.saveState().toBase64()).decode(),
            "column_layout_version": COLUMN_LAYOUT_VERSION,
            "header": bytes(self.tree.header().saveState().toBase64()).decode(),
            "tab": self.tabs.currentIndex(),
            # isVisible() is false while the window is hidden (tray quit).
            "log_visible": not self.log_dock.isHidden(),
            "filter": self.filter.text(),
        }
        write_json(self._ui_path(), data)

    def _reset_layout(self) -> None:
        self.resize(1280, 820)
        self.tree.reset_columns()
        self.log_dock.setVisible(True)
        self.actions["log"].setChecked(True)
        self.tabs.setCurrentIndex(0)
        self.filter.clear()

    # ------------------------------------------------------------------ closing
    def _quit(self) -> None:
        self._really_quit = True
        self.close()

    def closeEvent(self, event) -> None:  # noqa: N802
        if not self._really_quit and self.settings.close_to_tray and self._tray is not None:
            event.ignore()
            self.hide()
            if not self._tray_note_shown:
                self._tray_note_shown = True
                self._tray.notify("JDLite", "Still running in the tray — downloads continue.")
            return
        self._save_ui()
        save_settings(self.settings)
        stop = self.headless_stop
        if stop is not None:
            self.headless_stop = None
            try:
                stop()
            except Exception:
                log.warning("headless stop callback failed", exc_info=True)
        self._ui_timer.stop()
        self._clipboard_source.stop()
        self._folder_watch.stop()
        self._folder_watch_queue.clear()
        self.grabber.stop()
        self.manager.shutdown()
        self._teardown_tray()
        event.accept()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def changeEvent(self, event) -> None:  # noqa: N802
        from PyQt6.QtCore import QEvent

        if (event.type() == QEvent.Type.WindowStateChange
                and self.isMinimized() and self.settings.minimize_to_tray
                and self._tray is not None):
            QTimer.singleShot(0, self.hide)
        super().changeEvent(event)


__all__ = ["MainWindow"]
