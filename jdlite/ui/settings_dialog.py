"""Settings dialog (General / Downloads / LinkGrabber / Extraction / Advanced)."""
from __future__ import annotations

import copy
import importlib.util
import shutil
from pathlib import Path

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ..archive import library_report, tools_report
from ..automove import parse_extensions
from ..config import Settings
from ..engine_ytdlp import find_ytdlp

BROWSERS = [("", "None"), ("firefox", "Firefox"), ("chromium", "Chromium"),
            ("chrome", "Chrome"), ("brave", "Brave"), ("edge", "Edge"),
            ("vivaldi", "Vivaldi"), ("opera", "Opera"), ("safari", "Safari")]


def _spin(minimum: int, maximum: int, value: int, suffix: str = "") -> QSpinBox:
    box = QSpinBox()
    box.setRange(minimum, maximum)
    box.setValue(value)
    if suffix:
        box.setSuffix(suffix)
    box.setKeyboardTracking(False)
    return box


def _check(text: str, checked: bool, tip: str = "") -> QCheckBox:
    box = QCheckBox(text)
    box.setChecked(checked)
    if tip:
        box.setToolTip(tip)
    return box


def _page(form: QFormLayout) -> QWidget:
    widget = QWidget()
    form.setContentsMargins(14, 14, 14, 14)
    form.setSpacing(9)
    form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
    widget.setLayout(form)
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(QFrame.Shape.NoFrame)
    scroll.setWidget(widget)
    return scroll


class SettingsDialog(QDialog):
    def __init__(self, settings: Settings, colors: dict[str, str], parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Settings")
        self.settings = settings
        self.updated = copy.copy(settings)
        self.colors = colors
        self.resize(640, 560)

        layout = QVBoxLayout(self)
        tabs = QTabWidget()
        layout.addWidget(tabs, 1)

        # ---------------------------------------------------------- general
        form = QFormLayout()
        self.download_dir = QLineEdit(settings.download_dir)
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._browse_dir)
        folder_row = QHBoxLayout()
        folder_row.setContentsMargins(0, 0, 0, 0)
        folder_row.addWidget(self.download_dir, 1)
        folder_row.addWidget(browse)
        holder = QWidget()
        holder.setLayout(folder_row)
        form.addRow("Download folder", holder)

        self.theme = QComboBox()
        for index, label in enumerate(("Follow the desktop", "Dark (Breeze Dark)",
                                       "Light (Breeze Light)")):
            self.theme.addItem(label, index)
        self.theme.setCurrentIndex({"auto": 0, "dark": 1, "light": 2}.get(settings.theme, 0))
        form.addRow("Appearance", self.theme)

        self.folder_per_package = _check(
            "Create a folder for every package", settings.folder_per_package,
            "JDownloader stores each package in its own subfolder of the download directory")
        self.auto_start = _check("Start new downloads automatically", settings.auto_start)
        self.clipboard_monitor = _check(
            "Monitor the clipboard for links", settings.clipboard_monitor,
            "Copied URLs are added to the LinkGrabber and analysed")
        self.clipboard_auto_start = _check(
            "Move grabbed links to Downloads automatically", settings.clipboard_auto_start)
        raw_extensions = settings.auto_move_extensions_raw
        if isinstance(raw_extensions, str):
            extension_text = raw_extensions
        elif isinstance(raw_extensions, (list, tuple)):
            extension_text = ", ".join(str(item) for item in raw_extensions)
        else:
            extension_text = ", ".join(settings.auto_move_extensions)
        self.auto_move_extensions = QLineEdit(extension_text)
        self.auto_move_extensions.setPlaceholderText("e.g. mp4, pdf")
        self.auto_move_extensions.setClearButtonEnabled(True)
        self.auto_move_extensions.setToolTip(
            "Comma-separated file extensions for automatic moves. "
            "Wildcards such as *.mp4 are accepted. Leave empty to move every "
            "grabbed link. Case-insensitive; applies to the final extension "
            "of the link's file name or URL.")
        self.auto_move_extensions_error = QLabel("")
        self.auto_move_extensions_error.setWordWrap(True)
        self.auto_move_extensions_error.setStyleSheet("color: #b00020;")
        if settings.auto_move_extensions_invalid:
            self.auto_move_extensions_error.setText(
                "The saved auto-move extension list could not be parsed. "
                "Enter a valid list, or clear the field to move every "
                "grabbed link.")
        self.notify = _check("Show desktop notifications", settings.notify)
        self.show_gui_when_headless = _check(
            "Show the window while the headless agent runs",
            settings.show_gui_when_headless,
            "When you start the headless agent (jdlite agent serve), also "
            "open the JDLite window so you can watch links arrive and "
            "downloads run. Leave this off to run without a window.")
        for box in (self.folder_per_package, self.auto_start, self.clipboard_monitor,
                    self.clipboard_auto_start):
            form.addRow(box)
        form.addRow("Auto-move only these extensions", self.auto_move_extensions)
        form.addRow("", self.auto_move_extensions_error)
        form.addRow(self.notify)
        form.addRow(self.show_gui_when_headless)
        form.addRow(QLabel(""))
        self.tray_enabled = _check("Show a tray icon", settings.tray_enabled)
        self.close_to_tray = _check("Close to tray instead of quitting", settings.close_to_tray)
        self.minimize_to_tray = _check("Minimise to tray", settings.minimize_to_tray)
        for box in (self.tray_enabled, self.close_to_tray, self.minimize_to_tray):
            form.addRow(box)
        tabs.addTab(_page(form), "General")

        # ---------------------------------------------------------- downloads
        form = QFormLayout()
        self.max_concurrent = _spin(1, 16, settings.max_concurrent)
        self.chunks_per_file = _spin(1, 16, settings.chunks_per_file)
        self.max_per_host = _spin(1, 16, settings.max_per_host)
        self.retries = _spin(0, 20, settings.retries)
        self.timeout = _spin(5, 300, settings.timeout, " s")
        form.addRow("Simultaneous downloads", self.max_concurrent)
        form.addRow("Connections per file", self.chunks_per_file)
        form.addRow("Simultaneous downloads per host", self.max_per_host)
        form.addRow("Retries per connection", self.retries)
        form.addRow("Network timeout", self.timeout)
        form.addRow(QLabel(""))

        self.speed_limit = _spin(0, 1048576, settings.speed_limit_kib)
        self.speed_limit.setSpecialValueText("Unlimited")
        self.speed_limit.setSuffix(" KiB/s")
        self.speed_limit_enabled = _check("Limit the global download speed",
                                          settings.speed_limit_enabled)
        form.addRow(self.speed_limit_enabled)
        form.addRow("Speed limit", self.speed_limit)
        form.addRow(QLabel(""))

        self.proxy = QLineEdit(settings.proxy)
        self.proxy.setPlaceholderText("http://user:pass@host:port (optional)")
        self.user_agent = QLineEdit(settings.user_agent)
        form.addRow("Proxy", self.proxy)
        form.addRow("User agent", self.user_agent)
        tabs.addTab(_page(form), "Downloads")

        # ---------------------------------------------------------- linkgrabber
        form = QFormLayout()
        self.folder_watch_dir = QLineEdit(settings.folder_watch_dir)
        self.folder_watch_dir.setPlaceholderText(
            "Empty = FolderWatch off")
        self.folder_watch_dir.setClearButtonEnabled(True)
        self.folder_watch_dir.setToolTip(
            "Watch one folder for .txt, .html, .m3u, .url and .json files. "
            "A file is read after it stops changing. Its links go to the "
            "LinkGrabber, then the file moves to processed/ or error/.")
        watch_browse = QPushButton("Browse…")
        watch_browse.clicked.connect(self._browse_folder_watch)
        watch_row = QHBoxLayout()
        watch_row.setContentsMargins(0, 0, 0, 0)
        watch_row.addWidget(self.folder_watch_dir, 1)
        watch_row.addWidget(watch_browse)
        watch_holder = QWidget()
        watch_holder.setLayout(watch_row)
        form.addRow("FolderWatch folder", watch_holder)
        watch_hint = QLabel(
            "The folder is checked every second. Existing files are also "
            "picked up; a file must stay unchanged for two seconds. Files up "
            "to 8 MiB are read. Processed and error subfolders are created "
            "when needed.")
        watch_hint.setWordWrap(True)
        watch_hint.setProperty("dim", True)
        form.addRow("", watch_hint)
        form.addRow(QLabel(""))

        self.probe_links = _check("Check size and availability while grabbing",
                                  settings.probe_links)
        self.grab_all_page_links = _check(
            "Grab every link on a page, not only media/archives", settings.grab_all_page_links)
        self.expand_playlists = _check("Expand playlists into single links",
                                       settings.expand_playlists)
        self.max_crawl_links = _spin(10, 5000, settings.max_crawl_links)
        for box in (self.probe_links, self.grab_all_page_links, self.expand_playlists):
            form.addRow(box)
        form.addRow("Maximum links per page", self.max_crawl_links)
        form.addRow(QLabel(""))

        self.ytdlp_path = QLineEdit(settings.ytdlp_path)
        self.ytdlp_path.setPlaceholderText(shutil.which("yt-dlp") or "yt-dlp not installed")
        yt_browse = QPushButton("Browse…")
        yt_browse.clicked.connect(self._browse_ytdlp)
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.ytdlp_path, 1)
        row.addWidget(yt_browse)
        holder = QWidget()
        holder.setLayout(row)
        form.addRow("yt-dlp binary", holder)
        found = find_ytdlp(settings.ytdlp_path)
        self.ytdlp_status = QLabel(f"Found: {found}" if found else
                                   "Not found — media sites (YouTube, Vimeo, …) are unavailable")
        self.ytdlp_status.setProperty("dim", True)
        form.addRow("", self.ytdlp_status)
        try:
            matching_available = importlib.util.find_spec("yt_dlp") is not None
        except (ImportError, ValueError):
            matching_available = False
        self.use_ytdlp_extractors = _check(
            "Use every yt-dlp extractor to recognise links",
            settings.use_ytdlp_extractors,
            "yt-dlp ships about 1,750 site extractors. JDLite asks them which "
            "URLs they own, so supported sites outside the built-in media-host "
            "list still open with yt-dlp. URL matching uses the installed yt-dlp "
            "Python package (provided by distro packages); a standalone binary "
            "still downloads, but falls back to the built-in host list.")
        self.use_ytdlp_extractors.setEnabled(matching_available)
        form.addRow(self.use_ytdlp_extractors)
        extractor_status = QLabel(
            "URL matching uses the yt-dlp Python package and its ~1,750 site "
            "extractors." if matching_available else
            "URL matching needs the yt-dlp Python package (the distro package). "
            "A standalone binary still downloads, with the built-in host list "
            "and the opt-in page probe.")
        extractor_status.setWordWrap(True)
        extractor_status.setProperty("dim", True)
        form.addRow("", extractor_status)
        self.ytdlp_probe = _check(
            "Ask yt-dlp about unrecognized pages", settings.ytdlp_probe,
            "Opt-in: for a page that no site extractor owns, ask yt-dlp once "
            "whether it can extract media. Bounded per grab and cached.")
        form.addRow(self.ytdlp_probe)

        self.cookies_browser = QComboBox()
        for value, label in BROWSERS:
            self.cookies_browser.addItem(label, value)
        index = self.cookies_browser.findData(settings.ytdlp_cookies_browser)
        self.cookies_browser.setCurrentIndex(max(0, index))
        self.cookies_browser.setToolTip(
            "Lets yt-dlp reuse the login cookies of an installed browser")
        form.addRow("Browser cookies", self.cookies_browser)
        tabs.addTab(_page(form), "LinkGrabber")

        # ---------------------------------------------------------- extraction
        form = QFormLayout()
        self.auto_extract = _check("Extract archives after download",
                                   settings.auto_extract)
        self.extract_delete_archive = _check("Delete the archive after extraction",
                                             settings.extract_delete_archive)
        self.extract_subfolder = _check("Extract into a folder named after the archive",
                                        settings.extract_subfolder)
        for box in (self.auto_extract, self.extract_delete_archive, self.extract_subfolder):
            form.addRow(box)

        self.extract_target_dir = QLineEdit(settings.extract_target_dir)
        self.extract_target_dir.setPlaceholderText(
            "Empty = beside the archive; otherwise the extraction root")
        target_browse = QPushButton("Browse…")
        target_browse.clicked.connect(self._browse_extract_dir)
        target_row = QHBoxLayout()
        target_row.setContentsMargins(0, 0, 0, 0)
        target_row.addWidget(self.extract_target_dir, 1)
        target_row.addWidget(target_browse)
        target_holder = QWidget()
        target_holder.setLayout(target_row)
        form.addRow("Extraction folder", target_holder)

        self.extract_passwords = QPlainTextEdit("\n".join(settings.extract_passwords))
        self.extract_passwords.setPlaceholderText(
            "One archive password per line; tried in order")
        self.extract_passwords.setFixedHeight(90)
        self.extract_passwords.setToolTip(
            "Passwords are stored in settings.json in plain text. Wrong or "
            "missing passwords leave the download complete with an extraction error.")
        form.addRow("Archive passwords", self.extract_passwords)
        form.addRow(QLabel(""))
        form.addRow(QLabel("<b>Archive backend</b>"))
        backend = QLabel(library_report())
        backend.setWordWrap(True)
        form.addRow("libarchive", backend)
        form.addRow(QLabel("<b>External tools</b>"))
        report = tools_report()
        for tool, path in report.items():
            label = QLabel(f"{tool}: {path}" if path else f"{tool}: not installed")
            label.setProperty("dim", not bool(path))
            form.addRow(label)
        hint = QLabel("libarchive extracts RAR3/RAR5 and 7z in-process. Install "
                      "<b>unrar</b> or <b>7zip</b> for solid RAR archives and "
                      "multi-volume RAR sets; split <code>.001</code> volumes need "
                      "<b>7zip</b>. Alternatives: py7zr (7z only), rarfile, "
                      "libunrar bindings, patool.")
        hint.setWordWrap(True)
        hint.setProperty("dim", True)
        form.addRow(hint)
        tabs.addTab(_page(form), "Extraction")

        # ---------------------------------------------------------- advanced
        form = QFormLayout()
        self.reconnect_script = QLineEdit(settings.reconnect_script)
        self.reconnect_script.setPlaceholderText(
            "e.g. systemctl restart NetworkManager.service")
        script_browse = QPushButton("Browse…")
        script_browse.clicked.connect(self._browse_script)
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.reconnect_script, 1)
        row.addWidget(script_browse)
        holder = QWidget()
        holder.setLayout(row)
        form.addRow("Reconnect script", holder)
        self.reconnect_after = _spin(0, 20, settings.reconnect_after_errors)
        self.reconnect_after.setSpecialValueText("Never")
        form.addRow("Run it after errors", self.reconnect_after)

        self.log_level = QComboBox()
        for value in ("debug", "info", "warning", "error"):
            self.log_level.addItem(value.capitalize(), value)
        index = self.log_level.findData(settings.log_level)
        self.log_level.setCurrentIndex(max(0, index))
        form.addRow("Log level", self.log_level)

        reset = QPushButton("Reset window layout")
        reset.clicked.connect(self._emit_reset_layout)
        form.addRow("", reset)
        info = QLabel("Settings are stored in ~/.config/jdlite/settings.json. "
                      "Descriptors, passwords and download state never leave this computer.")
        info.setWordWrap(True)
        info.setProperty("dim", True)
        form.addRow(info)
        tabs.addTab(_page(form), "Advanced")

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._reset_layout = False

    # ------------------------------------------------------------------ helpers
    def _browse_dir(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "Download folder",
                                                self.download_dir.text())
        if path:
            self.download_dir.setText(path)

    def _browse_extract_dir(self) -> None:
        path = QFileDialog.getExistingDirectory(
            self, "Extraction folder", self.extract_target_dir.text())
        if path:
            self.extract_target_dir.setText(path)

    def _browse_folder_watch(self) -> None:
        path = QFileDialog.getExistingDirectory(
            self, "FolderWatch folder", self.folder_watch_dir.text())
        if path:
            self.folder_watch_dir.setText(path)

    def _browse_ytdlp(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Select the yt-dlp binary", "/usr/bin")
        if path:
            self.ytdlp_path.setText(path)

    def _browse_script(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Select a reconnect script", "/usr/bin")
        if path:
            self.reconnect_script.setText(path)

    def _emit_reset_layout(self) -> None:
        self._reset_layout = True
        self.updated.reset_layout_requested = True  # type: ignore[attr-defined]

    # ------------------------------------------------------------------ accept
    def accept(self) -> None:
        updated = self.updated
        updated.download_dir = self.download_dir.text().strip() or updated.download_dir
        updated.theme = {0: "auto", 1: "dark", 2: "light"}.get(
            self.theme.currentIndex(), "auto")
        updated.folder_per_package = self.folder_per_package.isChecked()
        updated.auto_start = self.auto_start.isChecked()
        updated.clipboard_monitor = self.clipboard_monitor.isChecked()
        updated.clipboard_auto_start = self.clipboard_auto_start.isChecked()
        raw_extensions = self.auto_move_extensions.text()
        extensions, invalid = parse_extensions(raw_extensions)
        if invalid:
            shown = ", ".join(invalid[:6])
            if len(invalid) > 6:
                shown += ", …"
            self.auto_move_extensions_error.setText(
                f"Invalid extension(s): {shown}. Use comma-separated values "
                "such as mp4, pdf (wildcards like *.mp4 are fine).")
            return
        self.auto_move_extensions_error.clear()
        updated.auto_move_extensions = extensions
        updated.auto_move_extensions_raw = None
        updated.notify = self.notify.isChecked()
        updated.show_gui_when_headless = self.show_gui_when_headless.isChecked()
        updated.tray_enabled = self.tray_enabled.isChecked()
        updated.close_to_tray = self.close_to_tray.isChecked()
        updated.minimize_to_tray = self.minimize_to_tray.isChecked()

        updated.max_concurrent = self.max_concurrent.value()
        updated.chunks_per_file = self.chunks_per_file.value()
        updated.max_per_host = self.max_per_host.value()
        updated.retries = self.retries.value()
        updated.timeout = self.timeout.value()
        updated.speed_limit_enabled = self.speed_limit_enabled.isChecked()
        updated.speed_limit_kib = self.speed_limit.value()
        updated.proxy = self.proxy.text().strip()
        updated.user_agent = self.user_agent.text().strip() or updated.user_agent

        watch_folder = self.folder_watch_dir.text().strip()
        if watch_folder and not Path(watch_folder).expanduser().is_dir():
            QMessageBox.warning(
                self, "FolderWatch folder",
                "Choose an existing folder, or clear the field to turn "
                "FolderWatch off.")
            return
        updated.folder_watch_dir = watch_folder
        updated.probe_links = self.probe_links.isChecked()
        updated.grab_all_page_links = self.grab_all_page_links.isChecked()
        updated.expand_playlists = self.expand_playlists.isChecked()
        updated.max_crawl_links = self.max_crawl_links.value()
        updated.ytdlp_path = self.ytdlp_path.text().strip()
        updated.use_ytdlp_extractors = self.use_ytdlp_extractors.isChecked()
        updated.ytdlp_probe = self.ytdlp_probe.isChecked()
        updated.ytdlp_cookies_browser = self.cookies_browser.currentData() or ""

        updated.auto_extract = self.auto_extract.isChecked()
        updated.extract_delete_archive = self.extract_delete_archive.isChecked()
        updated.extract_subfolder = self.extract_subfolder.isChecked()
        updated.extract_target_dir = self.extract_target_dir.text().strip()
        updated.extract_passwords = [line for line in
                                     self.extract_passwords.toPlainText().splitlines()
                                     if line][:50]

        updated.reconnect_script = self.reconnect_script.text().strip()
        updated.reconnect_after_errors = self.reconnect_after.value()
        updated.log_level = self.log_level.currentData() or "info"
        super().accept()


__all__ = ["SettingsDialog", "BROWSERS"]
