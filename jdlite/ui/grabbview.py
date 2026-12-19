"""The LinkGrabber tab: paste links, analyse them, move them to Downloads."""
from __future__ import annotations

import re

from PyQt6.QtCore import QSize, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QKeySequence, QShortcut
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..grabber import GrabPackage
from ..icons import icon
from ..linkfilter import GrabFilter
from ..net import CONTAINER_EXTENSIONS, format_size

CONTAINER_FILE_FILTER = (
    "Containers (" + " ".join(f"*{suffix}" for suffix in CONTAINER_EXTENSIONS)
    + ");;All files (*)"
)

HEADERS = ["File", "Host", "Size", "Quality", "Availability", "Comment", "Folder"]
COL_FILE, COL_HOST, COL_SIZE, COL_QUALITY, COL_AVAIL, COL_COMMENT, COL_FOLDER = range(7)
KEY_ROLE = Qt.ItemDataRole.UserRole + 1
NAME_ROLE = Qt.ItemDataRole.UserRole + 2
URL_ROLE = Qt.ItemDataRole.UserRole + 3
QUALITY_ROLE = Qt.ItemDataRole.UserRole + 4

AVAILABILITY = {
    "online": ("Online", "positive"),
    "offline": ("Offline", "negative"),
    "unknown": ("Unknown", "dim"),
}


class GrabTree(QTreeWidget):
    openRequested = pyqtSignal()
    contextAction = pyqtSignal(str, list)

    def __init__(self, colors: dict[str, str], parent=None) -> None:
        super().__init__(parent)
        self.colors = colors
        self._items: dict[str, QTreeWidgetItem] = {}
        self._package_items: dict[str, QTreeWidgetItem] = {}
        self._collapsed: set[str] = set()
        self._rebuilding = False
        self.itemExpanded.connect(self._on_expanded)
        self.itemCollapsed.connect(self._on_collapsed)
        self.setColumnCount(len(HEADERS))
        self.setHeaderLabels(HEADERS)
        self.setAlternatingRowColors(False)
        self.setUniformRowHeights(True)
        self.setSortingEnabled(True)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setAcceptDrops(False)
        self.setIconSize(QSize(16, 16))
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._show_menu)
        header = self.header()
        header.setStretchLastSection(True)
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        for column, width in enumerate((400, 130, 90, 120, 110, 150, 170)):
            header.resizeSection(column, width)

    def set_colors(self, colors: dict[str, str]) -> None:
        self.colors = colors

    def _on_expanded(self, item: QTreeWidgetItem) -> None:
        if self._rebuilding:
            return
        key = item.data(COL_FILE, KEY_ROLE)
        if isinstance(key, str):
            self._collapsed.discard(key)

    def _on_collapsed(self, item: QTreeWidgetItem) -> None:
        if self._rebuilding:
            return
        key = item.data(COL_FILE, KEY_ROLE)
        if isinstance(key, str):
            self._collapsed.add(key)

    def rebuild(self, packages: list[GrabPackage]) -> None:
        selected = self.selected_uids()
        self._rebuilding = True
        self.setSortingEnabled(False)
        self.clear()
        self._items.clear()
        self._package_items.clear()
        font = QFont(self.font())
        font.setBold(True)
        for package in packages:
            item = QTreeWidgetItem([""] * len(HEADERS))
            item.setText(COL_FILE, f"{package.name}  ({len(package.links)})")
            item.setIcon(COL_FILE, icon("folder", self.colors["dim"], 32))
            item.setText(COL_SIZE, format_size(package.total_size))
            item.setText(COL_COMMENT, package.comment)
            item.setText(COL_FOLDER, package.folder)
            item.setFont(COL_FILE, font)
            item.setData(COL_FILE, KEY_ROLE, package.key)
            item.setData(COL_FILE, NAME_ROLE, package.name)
            if package.folder:
                item.setToolTip(COL_FILE, f"{package.name}\nfolder: {package.folder}")
            self.addTopLevelItem(item)
            self._package_items[package.key] = item
            for link in package.links:
                child = QTreeWidgetItem([""] * len(HEADERS))
                child.setText(COL_FILE, link.display_name)
                child.setText(COL_HOST, link.host)
                child.setText(COL_SIZE, format_size(link.size))
                quality = link.meta.get("quality")
                if isinstance(quality, dict):
                    child.setText(COL_QUALITY, str(quality.get("label") or ""))
                    child.setToolTip(COL_QUALITY, "format: " + str(
                        quality.get("format") or "best"))
                media = link.meta.get("media")
                formats = media.get("formats") if isinstance(media, dict) else None
                choosable = bool(link.engine == "ytdlp" and isinstance(formats, list)
                                 and any(not row.get("audio_only")
                                         for row in formats if isinstance(row, dict)))
                child.setData(COL_FILE, QUALITY_ROLE, choosable)
                label, color_key = AVAILABILITY.get(link.availability, AVAILABILITY["unknown"])
                if link.engine == "ytdlp":
                    label = "Media" if link.availability == "unknown" else label
                child.setText(COL_AVAIL, label)
                child.setForeground(COL_AVAIL, QColor(self.colors[color_key]))
                child.setText(COL_COMMENT, link.comment)
                folder = package.effective_folder(link)
                child.setText(COL_FOLDER, folder)
                if folder:
                    child.setToolTip(COL_FOLDER, folder)
                child.setToolTip(COL_FILE, link.url)
                child.setData(COL_FILE, Qt.ItemDataRole.UserRole, link.uid)
                child.setData(COL_FILE, URL_ROLE, link.url)
                child.setIcon(COL_FILE, icon(
                    "check" if link.availability == "online" else "link",
                    self.colors[color_key], 32,
                ))
                item.addChild(child)
                self._items[link.uid] = child
            item.setExpanded(package.key not in self._collapsed)
        self._rebuilding = False
        self.setSortingEnabled(True)
        self.blockSignals(True)
        for uid, child in self._items.items():
            child.setSelected(uid in selected)
        self.blockSignals(False)
        self.resizeColumnToContents(COL_AVAIL)

    def selected_uids(self) -> set[str]:
        uids: set[str] = set()
        for item in self.selectedItems():
            uid = item.data(COL_FILE, Qt.ItemDataRole.UserRole)
            if uid:
                uids.add(str(uid))
                continue
            for index in range(item.childCount()):
                child_uid = item.child(index).data(COL_FILE, Qt.ItemDataRole.UserRole)
                if child_uid:
                    uids.add(str(child_uid))
        return uids

    def selected_package_keys(self) -> list[str]:
        keys: list[str] = []
        for item in self.selectedItems():
            holder = item.parent() if item.parent() is not None else item
            key = holder.data(COL_FILE, KEY_ROLE)
            if isinstance(key, str) and key not in keys:
                keys.append(key)
        return keys

    def selected_top_package_keys(self) -> list[str]:
        """Keys of package rows selected directly, not as a link's parent."""
        keys: list[str] = []
        for item in self.selectedItems():
            if item.parent() is not None:
                continue
            key = item.data(COL_FILE, KEY_ROLE)
            if isinstance(key, str) and key not in keys:
                keys.append(key)
        return keys

    def _show_menu(self, position) -> None:
        item = self.itemAt(position)
        if item is not None and not item.isSelected():
            self.clearSelection()
            item.setSelected(True)
        uids = self.selected_uids()
        keys = self.selected_package_keys()
        menu = QMenu(self)
        if item is not None and item.parent() is not None and len(uids) == 1:
            current = self._items.get(next(iter(uids)))
            if current is not None and current.data(COL_FILE, QUALITY_ROLE):
                quality = menu.addAction(icon("settings", self.colors["text"], 32),
                                         "Quality…")
                quality.triggered.connect(
                    lambda: self.contextAction.emit("quality", list(uids)))
            rename = menu.addAction(icon("edit", self.colors["text"], 32), "Rename file…")
            rename.triggered.connect(
                lambda: self.contextAction.emit("rename_link", list(uids)))
        if len(keys) >= 2:
            merge = menu.addAction(icon("folder", self.colors["text"], 32),
                                   "Merge selected packages")
            merge.triggered.connect(
                lambda: self.contextAction.emit("merge_packages", list(keys)))
        top_keys = self.selected_top_package_keys()
        if keys or uids:
            if menu.actions():
                menu.addSeparator()
            folder_menu = menu.addMenu(
                icon("folder", self.colors["text"], 32), "Download folder")
            folder = folder_menu.addAction("Set download folder…")
            folder.triggered.connect(
                lambda: self.contextAction.emit(
                    "set_folder", [list(top_keys), sorted(uids)]))
            clear = folder_menu.addAction("Clear download folder")
            clear.triggered.connect(
                lambda: self.contextAction.emit(
                    "clear_folder", [list(top_keys), sorted(uids)]))
        if uids:
            if menu.actions():
                menu.addSeparator()
            remove = menu.addAction(icon("remove", self.colors["text"], 32), "Remove")
            remove.triggered.connect(
                lambda: self.contextAction.emit("remove", list(uids)))
        if menu.actions():
            menu.exec(self.viewport().mapToGlobal(position))


class LinkGrabberPanel(QWidget):
    addRequested = pyqtSignal(list)
    pasteRequested = pyqtSignal()
    moveRequested = pyqtSignal()
    removeRequested = pyqtSignal(set)
    clearRequested = pyqtSignal()
    openRequested = pyqtSignal()
    renameLinkRequested = pyqtSignal(str)
    qualityRequested = pyqtSignal(str)
    mergeRequested = pyqtSignal(list)
    folderRequested = pyqtSignal(list, list)
    folderClearRequested = pyqtSignal(list, list)
    viewsChanged = pyqtSignal(list)
    viewChanged = pyqtSignal(str)
    filtersRequested = pyqtSignal()
    crawlerRulesRequested = pyqtSignal()

    def __init__(self, colors: dict[str, str], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.colors = colors
        self._busy = False
        self._views: list[dict] = []
        self._filters: list[GrabFilter] = []
        self._filtered_uids: set[str] = set()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(6)

        hint = QLabel("Paste one or more links — pages, playlists, containers or direct files.")
        hint.setProperty("dim", True)
        layout.addWidget(hint)

        self.input = QPlainTextEdit()
        self.input.setPlaceholderText(
            "https://example.com/file.zip\nhttps://www.youtube.com/watch?v=…\n~/links.txt"
        )
        self.input.setFixedHeight(92)
        layout.addWidget(self.input)

        buttons = QHBoxLayout()
        buttons.setSpacing(6)
        self.analyze_button = QPushButton("Analyze")
        self.analyze_button.setProperty("accent", True)
        self.analyze_button.clicked.connect(self._emit_add)
        paste = QPushButton("Paste")
        paste.clicked.connect(self.pasteRequested.emit)
        self.container_button = QPushButton("Add container…")
        self.container_button.clicked.connect(self._pick_container)
        clear = QPushButton("Clear list")
        clear.clicked.connect(self.clearRequested.emit)
        for widget in (self.analyze_button, paste, self.container_button):
            buttons.addWidget(widget)
        buttons.addStretch(1)
        buttons.addWidget(clear)
        layout.addLayout(buttons)

        filters = QHBoxLayout()
        filters.setSpacing(6)
        filters.addWidget(QLabel("View"))
        self.view_box = QComboBox()
        self.view_box.setMinimumWidth(150)
        self.view_box.setToolTip("Saved LinkGrabber filter views")
        self.view_box.currentIndexChanged.connect(self._apply_view)
        filters.addWidget(self.view_box)
        self.filter = QLineEdit()
        self.filter.setPlaceholderText("Filter links or packages…")
        self.filter.setClearButtonEnabled(True)
        self.filter.textChanged.connect(self._filter_items)
        filters.addWidget(self.filter, 1)
        self.regex = QCheckBox("Regex")
        self.regex.setToolTip("Interpret the filter as a regular expression")
        self.regex.toggled.connect(self._filter_items)
        filters.addWidget(self.regex)
        self.hide_matches = QCheckBox("Hide matches")
        self.hide_matches.setToolTip(
            "Invert the filter: hide matching links instead of showing only them")
        self.hide_matches.toggled.connect(self._filter_items)
        filters.addWidget(self.hide_matches)
        layout.addLayout(filters)

        tools = QHBoxLayout()
        tools.setSpacing(6)
        self.save_view_button = QPushButton("Save view…")
        self.save_view_button.setProperty("flat", True)
        self.save_view_button.clicked.connect(self._save_view)
        self.delete_view_button = QPushButton("Delete view")
        self.delete_view_button.setProperty("flat", True)
        self.delete_view_button.clicked.connect(self._delete_view)
        self.filters_button = QPushButton("Filters…")
        self.filters_button.setProperty("flat", True)
        self.filters_button.setToolTip("Permanently hide matching links")
        self.filters_button.clicked.connect(self.filtersRequested.emit)
        self.rules_button = QPushButton("Rules…")
        self.rules_button.setProperty("flat", True)
        self.rules_button.setToolTip(
            "LinkCrawler rules: rewrite links, add headers and run built-in site scripts")
        self.rules_button.clicked.connect(self.crawlerRulesRequested.emit)
        self.show_filtered = QCheckBox("Show filtered (0)")
        self.show_filtered.setEnabled(False)
        self.show_filtered.setToolTip(
            "Temporarily show links hidden by permanent filters so they can be "
            "inspected or moved")
        self.show_filtered.toggled.connect(self._filter_items)
        tools.addWidget(self.save_view_button)
        tools.addWidget(self.delete_view_button)
        tools.addWidget(self.filters_button)
        tools.addWidget(self.rules_button)
        tools.addWidget(self.show_filtered)
        tools.addStretch(1)
        self.move_button = QPushButton("Move to Downloads")
        self.move_button.setProperty("accent", True)
        self.move_button.clicked.connect(self.moveRequested.emit)
        remove = QPushButton("Remove")
        remove.clicked.connect(lambda: self.removeRequested.emit(self.tree.selected_uids()))
        tools.addWidget(self.move_button)
        tools.addWidget(remove)
        layout.addLayout(tools)

        self.tree = GrabTree(colors)
        self.tree.itemDoubleClicked.connect(lambda *_: self.openRequested.emit())
        self.tree.contextAction.connect(self._on_context_action)
        layout.addWidget(self.tree, 1)

        rename = QShortcut(QKeySequence("F2"), self.tree)
        rename.activated.connect(self._rename_current)

        footer = QHBoxLayout()
        self.status = QLabel("Ready")
        self.status.setProperty("dim", True)
        self.summary = QLabel("")
        self.summary.setProperty("dim", True)
        footer.addWidget(self.status)
        footer.addStretch(1)
        footer.addWidget(self.summary)
        layout.addLayout(footer)

        self.set_views([])
        self.set_filters([])

    # ------------------------------------------------------------------ actions
    def _emit_add(self) -> None:
        text = self.input.toPlainText()
        urls = [line.strip() for line in text.splitlines() if line.strip()]
        if urls:
            self.addRequested.emit(urls)
            self.input.clear()

    def insert_text(self, text: str) -> None:
        if not text:
            return
        current = self.input.toPlainText()
        self.input.setPlainText((current + "\n" + text).strip())

    def _pick_container(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Add container file", "", CONTAINER_FILE_FILTER)
        if path:
            self.addRequested.emit([path])

    def focus_input(self) -> None:
        self.input.setFocus()

    def set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.analyze_button.setEnabled(not busy)

    def set_status(self, text: str) -> None:
        self.status.setText(text or "Ready")

    def set_colors(self, colors: dict[str, str]) -> None:
        self.colors = colors
        self.tree.set_colors(colors)

    def rebuild(self, packages: list[GrabPackage]) -> None:
        self.tree.rebuild(packages)
        count = sum(len(package.links) for package in packages)
        size = sum(package.total_size or 0 for package in packages)
        if count:
            self.summary.setText(f"{count} link(s)  ·  {format_size(size)}")
        else:
            self.summary.setText("Nothing grabbed yet")
        self.move_button.setEnabled(count > 0)
        self._filter_items(self.filter.text())

    def selected_uids(self) -> set[str]:
        return self.tree.selected_uids()

    # ------------------------------------------------------------------ views
    def set_views(self, views: list[dict]) -> None:
        """Replace the saved views without changing the active filter."""
        current = self._current_view_name()
        clean = [dict(view) for view in views
                 if isinstance(view, dict) and str(view.get("name") or "").strip()]
        self._views = clean
        self.view_box.blockSignals(True)
        self.view_box.clear()
        self.view_box.addItem("All links", "")
        for view in clean:
            self.view_box.addItem(str(view.get("name")), str(view.get("name")))
        index = self.view_box.findData(current) if current else 0
        self.view_box.setCurrentIndex(max(0, index))
        self.view_box.blockSignals(False)
        self.delete_view_button.setEnabled(self.view_box.currentIndex() > 0)

    def _current_view_name(self) -> str:
        if not hasattr(self, "view_box") or self.view_box.currentIndex() < 0:
            return ""
        return str(self.view_box.currentData() or "")

    def _view_named(self, name: str) -> dict | None:
        for view in self._views:
            if str(view.get("name")) == name:
                return view
        return None

    def _apply_view(self, index: int) -> None:
        if index < 0:
            return
        view = self._view_named(str(self.view_box.itemData(index) or ""))
        pattern = str(view.get("pattern") or "") if view else ""
        regex = bool(view.get("regex")) if view else False
        hide = bool(view.get("hide")) if view else False
        self.filter.blockSignals(True)
        self.regex.blockSignals(True)
        self.hide_matches.blockSignals(True)
        self.filter.setText(pattern)
        self.regex.setChecked(regex)
        self.hide_matches.setChecked(hide)
        self.filter.blockSignals(False)
        self.regex.blockSignals(False)
        self.hide_matches.blockSignals(False)
        self.delete_view_button.setEnabled(index > 0)
        self._filter_items(pattern)
        if index >= 0:
            self.viewChanged.emit(str(self.view_box.itemData(index) or ""))

    def _save_view(self) -> None:
        current = self._current_view_name()
        suggested = current or f"View {len(self._views) + 1}"
        name, ok = QInputDialog.getText(self, "Save view", "View name:", text=suggested)
        name = name.strip()
        if not ok or not name:
            return
        view = {
            "name": name,
            "pattern": self.filter.text().strip(),
            "regex": self.regex.isChecked(),
            "hide": self.hide_matches.isChecked(),
        }
        existing = self._view_named(name)
        if existing is None:
            self._views.append(view)
        else:
            existing.update(view)
        self.set_views(self._views)
        index = self.view_box.findData(name)
        self.view_box.setCurrentIndex(max(0, index))
        self.viewsChanged.emit([dict(item) for item in self._views])

    def _delete_view(self) -> None:
        name = self._current_view_name()
        if not name:
            return
        self._views = [view for view in self._views if str(view.get("name")) != name]
        self.set_views(self._views)
        self.view_box.setCurrentIndex(0)
        self._apply_view(0)
        self.viewsChanged.emit([dict(item) for item in self._views])

    def select_view(self, name: str) -> bool:
        """Activate a saved view by name, restoring it across restarts."""
        if not name:
            return False
        index = self.view_box.findData(name)
        if index < 0:
            return False
        self.view_box.setCurrentIndex(index)
        return True

    def set_filters(self, filters: list[dict]) -> None:
        self._filters = [GrabFilter.from_dict(item) for item in filters
                         if isinstance(item, dict)]
        self._filter_items(self.filter.text())

    def filtered_uids(self) -> set[str]:
        """Links hidden by permanent filters, regardless of the restore toggle."""
        return set(self._filtered_uids)

    def movable_uids(self, uids: set[str]) -> set[str]:
        """Apply the permanent-filter policy to a manual move.

        Manual moves may use Show filtered to include hidden rows.  Automatic
        moves never use this path; AutoMovePolicy owns their filter exclusion.
        """
        chosen = set(uids)
        if self.show_filtered.isChecked():
            return chosen
        return chosen - self._filtered_uids

    def visible_uids(self) -> set[str]:
        """Links currently visible after permanent filters and the active view."""
        result: set[str] = set()
        for index in range(self.tree.topLevelItemCount()):
            package_item = self.tree.topLevelItem(index)
            if package_item.isHidden():
                continue
            for child_index in range(package_item.childCount()):
                child = package_item.child(child_index)
                if child.isHidden():
                    continue
                uid = child.data(COL_FILE, Qt.ItemDataRole.UserRole)
                if uid:
                    result.add(str(uid))
        return result

    def _rename_current(self) -> None:
        uids = self.tree.selected_uids()
        if len(uids) == 1:
            self.renameLinkRequested.emit(next(iter(uids)))

    def _on_context_action(self, action: str, values: list) -> None:
        if action == "rename_link" and values:
            self.renameLinkRequested.emit(str(values[0]))
        elif action == "quality" and values:
            self.qualityRequested.emit(str(values[0]))
        elif action == "merge_packages":
            self.mergeRequested.emit([str(value) for value in values])
        elif action in ("set_folder", "clear_folder"):
            keys = [str(value) for value in values[0]]
            uids = [str(value) for value in values[1]]
            if action == "set_folder":
                self.folderRequested.emit(keys, uids)
            else:
                self.folderClearRequested.emit(keys, uids)
        elif action == "remove":
            self.removeRequested.emit({str(value) for value in values})

    # ------------------------------------------------------------------ filtering
    def _filter_items(self, *_args) -> None:
        needle = (self.filter.text() or "").strip()
        matcher = None
        invalid = False
        if needle and self.regex.isChecked():
            try:
                matcher = re.compile(needle, re.IGNORECASE)
                self.filter.setToolTip("")
            except re.error as exc:
                self.filter.setToolTip(f"Invalid regular expression: {exc}")
                invalid = True
        else:
            self.filter.setToolTip("")
        view_active = bool(needle) and not invalid
        lowered = needle.lower()

        def matches(fields: list[str]) -> bool:
            # Apply an anchored regex to each field, not to one concatenated
            # string: ``\.pdf$`` must match the file name even when the host or
            # status follows it in the row.
            if matcher is not None:
                return any(matcher.search(field) is not None
                           for field in fields if field)
            return lowered in " ".join(fields).lower()

        hide = self.hide_matches.isChecked()
        show_filtered = self.show_filtered.isChecked()
        filter_count = 0
        filtered_uids: set[str] = set()
        filters_on = any(rule.enabled and rule.pattern.strip()
                         for rule in self._filters)
        for index in range(self.tree.topLevelItemCount()):
            package_item = self.tree.topLevelItem(index)
            package_fields = [
                str(package_item.data(COL_FILE, NAME_ROLE) or package_item.text(COL_FILE)),
                package_item.text(COL_COMMENT),
                package_item.text(COL_FOLDER),
            ]
            package_filtered = any(rule.matches(package_fields)
                                   for rule in self._filters)
            package_match = matches(package_fields) if view_active else False
            hide_package_view = bool(view_active and hide and package_match)
            visible = 0
            for child_index in range(package_item.childCount()):
                child = package_item.child(child_index)
                fields = [child.text(column) for column in
                          (COL_FILE, COL_HOST, COL_QUALITY, COL_COMMENT,
                           COL_AVAIL, COL_FOLDER)]
                fields.append(str(child.data(COL_FILE, URL_ROLE) or ""))
                filtered = package_filtered or any(rule.matches(fields)
                                                   for rule in self._filters)
                if filtered:
                    filter_count += 1
                    uid = child.data(COL_FILE, Qt.ItemDataRole.UserRole)
                    if uid:
                        filtered_uids.add(str(uid))
                if filtered and not show_filtered:
                    show = False
                elif hide_package_view:
                    show = False
                elif view_active:
                    child_match = matches(fields)
                    show = (not child_match) if hide else (child_match or package_match)
                else:
                    show = True
                child.setHidden(not show)
                visible += 1 if show else 0
            package_item.setHidden(visible == 0 and (filters_on or view_active))

        self._filtered_uids = filtered_uids
        if filter_count == 0 and self.show_filtered.isChecked():
            # Removing the last filter must not leave a disabled checkbox that
            # would auto-reveal matches of a filter added later.
            self.show_filtered.blockSignals(True)
            self.show_filtered.setChecked(False)
            self.show_filtered.blockSignals(False)
        self.show_filtered.setText(f"Show filtered ({filter_count})")
        self.show_filtered.setEnabled(filter_count > 0)


__all__ = ["AVAILABILITY", "GrabTree", "LinkGrabberPanel", "QColor"]
