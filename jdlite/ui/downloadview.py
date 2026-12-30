"""The Downloads tree: packages, links, painted progress bars and sorting."""
from __future__ import annotations

from PyQt6.QtCore import QRectF, QSize, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QIcon, QPainter
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QHeaderView,
    QMenu,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTreeWidget,
    QTreeWidgetItem,
)

from ..icons import icon
from ..models import Link, Package, State
from ..net import format_eta, format_size, format_speed, format_timestamp
from ..theme import state_color, state_icon_name
from .widgets import human_progress

COL_FILE = 0
COL_HOST = 1
COL_SIZE = 2
COL_PROGRESS = 3
COL_SPEED = 4
COL_CONNECTIONS = 5
COL_ETA = 6
COL_STATUS = 7
COL_ADDED = 8
COL_COMMENT = 9

HEADERS = ["File", "Host", "Size", "Progress", "Speed", "Connections", "ETA",
           "Status", "Added", "Comment"]
#: Version 1 was the implicit old 9-column layout without Connections.  Bump
#: when columns are added, removed, reordered or hidden by default.  An older
#: saved header state maps columns by index, so it must not be restored.
COLUMN_LAYOUT_VERSION = 2
COLUMN_WIDTHS = {
    COL_FILE: 330, COL_HOST: 100, COL_SIZE: 85, COL_PROGRESS: 140,
    COL_SPEED: 88, COL_CONNECTIONS: 96, COL_ETA: 68, COL_STATUS: 125,
    COL_ADDED: 136, COL_COMMENT: 110,
}

SORT_ROLE = Qt.ItemDataRole.UserRole + 1
PROGRESS_ROLE = Qt.ItemDataRole.UserRole + 2
KIND_ROLE = Qt.ItemDataRole.UserRole + 3


def link_status(link: Link) -> str:
    """Status text for a link row; a failed extraction outranks Finished."""
    if link.extraction_failed:
        return "Extraction failed"
    return State.label(link.state)


def link_status_style(link: Link, colors: dict[str, str]) -> tuple[str, str, str]:
    """(status text, colour, icon name) for a link row."""
    if link.extraction_failed:
        return link_status(link), colors["negative"], "error"
    return (link_status(link), state_color(colors, link.state),
            state_icon_name(link.state))


def _set_connection_cell(item: QTreeWidgetItem, count: int) -> None:
    """Show a row's live connection count in its own sortable column."""
    count = max(0, int(count or 0))
    item.setText(COL_CONNECTIONS, str(count) if count else "")
    item.setData(COL_CONNECTIONS, SORT_ROLE, count)
    item.setToolTip(
        COL_CONNECTIONS,
        f"{count} active connection{'s' if count != 1 else ''} (worker threads)"
        if count else "")


class SortItem(QTreeWidgetItem):
    """Sorts by the numeric key stored in ``SORT_ROLE`` instead of the text."""

    def __lt__(self, other: "QTreeWidgetItem") -> bool:  # type: ignore[override]
        tree = self.treeWidget()
        column = tree.sortColumn() if tree is not None else 0
        left = self.data(column, SORT_ROLE)
        right = other.data(column, SORT_ROLE) if isinstance(other, QTreeWidgetItem) else None
        if left is None and right is None:
            return False
        if left is None:
            return False
        if right is None:
            return True
        try:
            return left < right
        except TypeError:
            return str(left) < str(right)


class ProgressDelegate(QStyledItemDelegate):
    """Paints the JDownloader-style progress bar inside the cell."""

    def __init__(self, colors: dict[str, str], parent=None) -> None:
        super().__init__(parent)
        self.colors = colors

    def set_colors(self, colors: dict[str, str]) -> None:
        self.colors = colors

    def paint(self, painter: QPainter, option: QStyleOptionViewItem,
              index) -> None:
        data = index.data(PROGRESS_ROLE)
        if not isinstance(data, dict):
            super().paint(painter, option, index)
            return
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(option.rect)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        colors = self.colors
        if selected:
            painter.fillRect(option.rect, QColor(colors["selection"]))
        bar = rect.adjusted(5, 5, -5, -5)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(colors["base"]))
        painter.drawRoundedRect(bar, 3, 3)

        progress = data.get("progress")
        color = QColor(data.get("color") or colors["accent"])
        if progress is not None and progress > 0:
            filled = QRectF(bar)
            filled.setWidth(max(2.0, bar.width() * max(0.0, min(1.0, float(progress)))))
            painter.setBrush(color)
            painter.drawRoundedRect(filled, 3, 3)
        elif data.get("indeterminate"):
            filled = QRectF(bar)
            filled.setWidth(bar.width() * 0.35)
            painter.setBrush(QColor(color.red(), color.green(), color.blue(), 110))
            painter.drawRoundedRect(filled, 3, 3)

        text = data.get("text") or ""
        if text:
            font = QFont(option.font)
            font.setPointSizeF(max(7.0, font.pointSizeF() - 1.0))
            painter.setFont(font)
            painter.setPen(QColor(colors["text"]))
            painter.drawText(bar, Qt.AlignmentFlag.AlignCenter, text)
        painter.restore()

    def sizeHint(self, option: QStyleOptionViewItem, index) -> QSize:
        hint = super().sizeHint(option, index)
        return QSize(hint.width(), max(24, hint.height()) + 2)


class DownloadTree(QTreeWidget):
    contextAction = pyqtSignal(str, list)
    urlsDropped = pyqtSignal(list)
    selectionInfo = pyqtSignal(dict)
    openItem = pyqtSignal(str)

    def __init__(self, manager, colors: dict[str, str], parent=None) -> None:
        super().__init__(parent)
        self.manager = manager
        self.colors = colors
        self._link_items: dict[str, QTreeWidgetItem] = {}
        self._package_items: dict[str, QTreeWidgetItem] = {}
        self._filter = ""
        self._rebuilding = False
        self._collapsed: set[str] = set()

        self.setColumnCount(len(HEADERS))
        self.setHeaderLabels(HEADERS)
        self.headerItem().setToolTip(
            COL_CONNECTIONS,
            "Active download connections (one worker thread per connection)")
        self.setAlternatingRowColors(False)
        self.setUniformRowHeights(True)
        self.setRootIsDecorated(True)
        self.setSortingEnabled(True)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.setAcceptDrops(True)
        self.setIconSize(QSize(16, 16))
        self.setIndentation(18)
        self.setAnimated(False)

        header = self.header()
        header.setStretchLastSection(True)
        header.setSectionsMovable(True)
        header.setHighlightSections(False)
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        for column, width in COLUMN_WIDTHS.items():
            header.resizeSection(column, width)
        header.setSectionResizeMode(COL_PROGRESS, QHeaderView.ResizeMode.Interactive)
        header.setSortIndicator(COL_ADDED, Qt.SortOrder.AscendingOrder)

        self.delegate = ProgressDelegate(colors, self)
        self.setItemDelegateForColumn(COL_PROGRESS, self.delegate)

        self.customContextMenuRequested.connect(self._show_menu)
        self.itemSelectionChanged.connect(self._emit_selection)
        self.itemDoubleClicked.connect(self._on_double_click)
        self.itemExpanded.connect(self._on_expanded)
        self.itemCollapsed.connect(self._on_collapsed)
        self.header().setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.header().customContextMenuRequested.connect(self._header_menu)

    # ------------------------------------------------------------------ building
    def set_colors(self, colors: dict[str, str]) -> None:
        self.colors = colors
        self.delegate.set_colors(colors)
        self.rebuild()

    def _on_expanded(self, item: QTreeWidgetItem) -> None:
        if self._rebuilding:
            return
        data = item.data(COL_FILE, KIND_ROLE)
        if isinstance(data, tuple) and data[0] == "package":
            self._collapsed.discard(data[1])

    def _on_collapsed(self, item: QTreeWidgetItem) -> None:
        if self._rebuilding:
            return
        data = item.data(COL_FILE, KIND_ROLE)
        if isinstance(data, tuple) and data[0] == "package":
            self._collapsed.add(data[1])

    def rebuild(self) -> None:
        selected = set(self.selected_link_uids())
        self._rebuilding = True
        sorting = self.isSortingEnabled()
        self.setSortingEnabled(False)
        self.clear()
        self._link_items.clear()
        self._package_items.clear()

        for package in self.manager.packages:
            package_item = self._make_package_item(package)
            self.addTopLevelItem(package_item)
            self._package_items[package.uid] = package_item
            for link in package.links:
                item = self._make_link_item(link)
                package_item.addChild(item)
                self._link_items[link.uid] = item
            package_item.setExpanded(package.uid not in self._collapsed)
            self._refresh_package(package_item, package)
        self.setSortingEnabled(sorting)
        self._rebuilding = False
        self._apply_filter()
        self._restore_selection(selected)

    def _make_package_item(self, package: Package) -> SortItem:
        item = SortItem([""] * len(HEADERS))
        item.setData(COL_FILE, KIND_ROLE, ("package", package.uid))
        item.setData(COL_ADDED, SORT_ROLE, package.added)
        item.setData(COL_FILE, SORT_ROLE, package.name.lower())
        font = QFont(self.font())
        font.setBold(True)
        item.setFont(COL_FILE, font)
        return item

    def _make_link_item(self, link: Link) -> SortItem:
        item = SortItem([""] * len(HEADERS))
        item.setData(COL_FILE, KIND_ROLE, ("link", link.uid))
        item.setToolTip(COL_FILE, link.url)
        item.setData(COL_FILE, SORT_ROLE, link.display_name.lower())
        item.setData(COL_ADDED, SORT_ROLE, link.added)
        self._fill_link_item(item, link)
        return item

    def _fill_link_item(self, item: QTreeWidgetItem, link: Link) -> None:
        colors = self.colors
        state = link.state
        status, status_color, status_icon = link_status_style(link, colors)
        item.setText(COL_FILE, link.display_name)
        item.setIcon(COL_FILE, icon(status_icon, status_color, 32))
        item.setText(COL_HOST, link.host)
        item.setData(COL_SIZE, SORT_ROLE, link.size if link.size is not None else -1)
        item.setText(COL_SIZE, format_size(link.size))
        item.setText(COL_SPEED, format_speed(link.speed) if state == State.ACTIVE else "")
        item.setData(COL_SPEED, SORT_ROLE, link.speed)
        connections = int(link.connections or 0) if state == State.ACTIVE else 0
        _set_connection_cell(item, connections)
        item.setText(COL_ETA, format_eta(link.eta) if state == State.ACTIVE else "")
        item.setData(COL_ETA, SORT_ROLE, link.eta if link.eta is not None else -1)
        if state in (State.QUEUED, State.PAUSED) and link.progress:
            status = f"{status} {human_progress(link.progress)}"
        item.setText(COL_STATUS, status)
        item.setData(COL_STATUS, SORT_ROLE, status.lower())
        item.setToolTip(COL_STATUS, (link.extraction_error or link.error) or status)
        item.setForeground(COL_STATUS, QColor(status_color))
        item.setText(COL_ADDED, format_timestamp(link.added))
        quality = link.meta.get("quality")
        quality_label = str(quality.get("label") or "") if isinstance(quality, dict) else ""
        comment = "  ".join(part for part in (link.comment, quality_label) if part)
        item.setText(COL_COMMENT, comment)
        item.setToolTip(COL_COMMENT, comment or link.path)
        if isinstance(quality, dict) and quality.get("format"):
            item.setToolTip(COL_FILE, f"{link.url}\nformat: {quality['format']}")
        if link.error:
            item.setToolTip(COL_FILE, f"{link.url}\n{link.error}")
        progress = link.progress
        item.setData(COL_PROGRESS, SORT_ROLE, progress if progress is not None else -1)
        text = human_progress(progress)
        if state == State.ACTIVE and progress is None:
            text = "streaming"
        item.setData(COL_PROGRESS, PROGRESS_ROLE, {
            "progress": progress,
            "text": text,
            "color": status_color,
            "indeterminate": state in (State.EXTRACTING, State.ACTIVE) and progress is None,
        })

    def _refresh_package(self, item: QTreeWidgetItem, package: Package) -> None:
        colors = self.colors
        pending = package.pending_links()
        running = any(link.state == State.ACTIVE for link in package.links)
        item.setText(COL_FILE, f"{package.name}  ({len(package.links)})")
        item.setIcon(COL_FILE, icon("folder", colors["dim"], 32))
        item.setText(COL_SIZE, format_size(package.total_size))
        item.setData(COL_SIZE, SORT_ROLE, package.total_size or -1)
        states = list(package.iter_states())
        failures = [link for link in package.links if link.extraction_failed]
        challenged = [link for link in package.links
                      if link.state == State.CHALLENGE]
        if states and all(state in (State.FINISHED, State.SKIPPED,
                                    State.UNVERIFIED) for state in states):
            if failures:
                label = ("Extraction failed" if len(failures) == 1
                         else f"{len(failures)} extraction failures")
                color = colors["negative"]
            elif State.UNVERIFIED in states:
                label, color = "File exists", colors["warning"]
            else:
                label, color = "Finished", colors["positive"]
        elif challenged:
            label = ("Captcha waiting" if len(challenged) == 1
                     else f"{len(challenged)} captchas waiting")
            color = colors["warning"]
        elif any(state == State.FAILED for state in states) and not pending:
            label, color = "Error", colors["negative"]
        elif running:
            active = sum(1 for link in package.links if link.state == State.ACTIVE)
            label, color = f"Downloading {active}", colors["accent"]
        elif any(state == State.EXTRACTING for state in states):
            # Extraction is post-processing: the child row says Extracting and
            # the package must not fall through to "N pending".
            label, color = "Extracting", colors["accent"]
        elif pending:
            label, color = f"{len(pending)} pending", colors["dim"]
        else:
            label, color = "Empty", colors["dim"]
        item.setText(COL_STATUS, label)
        item.setData(COL_STATUS, SORT_ROLE, label.lower())
        item.setForeground(COL_STATUS, QColor(color))
        progress = package.progress
        item.setData(COL_PROGRESS, SORT_ROLE,
                     progress if progress is not None else -1)
        item.setData(COL_PROGRESS, PROGRESS_ROLE, {
            "progress": progress,
            "text": human_progress(progress),
            "color": color,
            "indeterminate": running and package.progress is None,
        })
        speed = sum(link.speed for link in package.links)
        item.setText(COL_SPEED, format_speed(speed) if speed else "")
        item.setData(COL_SPEED, SORT_ROLE, speed)
        connections = sum(int(link.connections or 0) for link in package.links
                          if link.state == State.ACTIVE)
        _set_connection_cell(item, connections)
        item.setText(COL_ADDED, format_timestamp(package.added))
        item.setText(COL_COMMENT, package.comment)
        if package.folder:
            item.setToolTip(COL_FILE, f"{package.name}\nfolder: {package.folder}")

    # ------------------------------------------------------------------ updates
    def update_link(self, uid: str) -> None:
        item = self._link_items.get(uid)
        if item is None:
            return
        found = self.manager.lookup(uid)
        if not found:
            return
        package, link = found
        self._fill_link_item(item, link)
        package_item = self._package_items.get(package.uid)
        if package_item is not None:
            self._refresh_package(package_item, package)
        if item.isSelected() or (package_item is not None
                                 and package_item.isSelected()):
            # The details strip must not keep a stale state (a late extraction
            # failure, a retry) or stale progress for the selected row or
            # selected package.
            self._emit_selection()

    def update_package(self, uid: str) -> None:
        item = self._package_items.get(uid)
        if item is None:
            return
        package = self.manager.find_package(uid)
        if package is not None:
            self._refresh_package(item, package)

    def refresh_packages(self) -> None:
        for uid, item in self._package_items.items():
            package = self.manager.find_package(uid)
            if package is not None:
                self._refresh_package(item, package)

    def _restore_selection(self, uids: set[str]) -> None:
        if not uids:
            return
        self.blockSignals(True)
        for uid, item in self._link_items.items():
            item.setSelected(uid in uids)
        self.blockSignals(False)

    # ------------------------------------------------------------------ selection
    def selected_kinds(self) -> list[tuple[str, str]]:
        result = []
        for item in self.selectedItems():
            data = item.data(COL_FILE, KIND_ROLE)
            if isinstance(data, tuple) and len(data) == 2:
                result.append((data[0], data[1]))
        return result

    def selected_link_uids(self) -> list[str]:
        uids = [uid for kind, uid in self.selected_kinds() if kind == "link"]
        if uids:
            return uids
        # A package selection means "all of its links".
        expanded: list[str] = []
        for kind, uid in self.selected_kinds():
            if kind != "package":
                continue
            item = self._package_items.get(uid)
            if item is None:
                continue
            for index in range(item.childCount()):
                child = item.child(index)
                data = child.data(COL_FILE, KIND_ROLE)
                if isinstance(data, tuple) and data[0] == "link":
                    expanded.append(data[1])
        return expanded

    def selected_package_uids(self) -> list[str]:
        return [uid for kind, uid in self.selected_kinds() if kind == "package"]

    def _emit_selection(self) -> None:
        uids = self.selected_link_uids()
        info: dict = {"count": len(uids), "size": 0, "remaining": 0, "speed": 0.0,
                      "connections": 0}
        name = ""
        for uid in uids:
            found = self.manager.lookup(uid)
            if not found:
                continue
            _package, link = found
            info["size"] += link.size or 0
            info["remaining"] += link.remaining or 0
            info["speed"] += link.speed
            connections = (int(link.connections or 0)
                           if link.state == State.ACTIVE else 0)
            info["connections"] += connections
            if len(uids) == 1:
                # A stale same-size file is not verified completion.
                completed = 0 if link.state == State.UNVERIFIED else link.downloaded
                info.update({
                    "name": link.display_name,
                    "host": link.host,
                    "url": link.url,
                    "path": link.path,
                    "state": link_status(link),
                    "error": link.extraction_error or link.error,
                    "connections": connections,
                    "eta": format_eta(link.eta),
                    "completed": completed,
                })
        info["name"] = info.get("name", name)
        self.selectionInfo.emit(info)

    def select_all_links(self) -> None:
        self.blockSignals(True)
        for item in self._link_items.values():
            item.setSelected(True)
        self.blockSignals(False)
        self._emit_selection()

    # ------------------------------------------------------------------ filtering
    def set_filter(self, text: str) -> None:
        self._filter = (text or "").strip().lower()
        self._apply_filter()

    def _apply_filter(self) -> None:
        needle = self._filter
        for package_uid, package_item in self._package_items.items():
            visible_children = 0
            for index in range(package_item.childCount()):
                child = package_item.child(index)
                haystack = " ".join(child.text(column) for column in
                                    (COL_FILE, COL_HOST, COL_STATUS, COL_COMMENT)).lower()
                match = not needle or needle in haystack
                child.setHidden(not match)
                if match:
                    visible_children += 1
            package_text = package_item.text(COL_FILE).lower()
            hide_package = bool(needle) and visible_children == 0 and needle not in package_text
            package_item.setHidden(hide_package)

    # ------------------------------------------------------------------ menu
    def _show_menu(self, position) -> None:
        item = self.itemAt(position)
        if item is not None and not item.isSelected():
            self.clearSelection()
            item.setSelected(True)
        uids = self.selected_link_uids()
        packages = self.selected_package_uids()
        menu = QMenu(self)
        has_links = bool(uids)
        single = uids[0] if len(uids) == 1 else None

        def add(label: str, action: str, icon_name: str = "", enabled: bool = True):
            entry = menu.addAction(icon(icon_name, self.colors["text"], 32) if icon_name else QIcon(),
                                   label)
            entry.setEnabled(enabled)
            entry.triggered.connect(lambda: self.contextAction.emit(action, uids))
            return entry

        found = self.manager.lookup(single) if single else None
        if found and found[1].state in (State.FINISHED, State.SKIPPED,
                                        State.UNVERIFIED):
            add("Open file", "open_file", "open")
        add("Extract now", "extract_now", "archive",
            any(self.manager.can_extract_now(uid) for uid in uids))
        renameable = bool(found and found[1].state in
                          (State.QUEUED, State.FAILED))
        qualityable = False
        if found is not None and renameable and found[1].engine == "ytdlp":
            media = found[1].meta.get("media")
            rows = media.get("formats") if isinstance(media, dict) else None
            qualityable = isinstance(rows, list) and any(
                not row.get("audio_only") for row in rows
                if isinstance(row, dict))
        add("Quality…", "quality", "settings", qualityable)
        add("Rename file…", "rename_file", "edit", renameable)
        add("Change download location…", "change_location", "folder",
            any(self.manager.can_change_location(uid) for uid in uids))
        if found and found[1].state == State.CHALLENGE:
            add("Captcha hand-off…", "open_captcha", "captcha")
        if single:
            menu.addSeparator()
        add("Start", "start", "start", has_links)
        add("Pause", "pause", "pause", has_links)
        add("Stop", "stop", "stop", has_links)
        add("Force download", "force", "download", has_links)
        menu.addSeparator()
        add("Remove from list", "remove", "remove", has_links or bool(packages))
        add("Remove and delete files", "remove_files", "remove", has_links)
        menu.addSeparator()
        add("Copy URL", "copy_url", "link", bool(single))
        add("Open URL in browser", "open_browser", "open", bool(single))
        add("Open containing folder", "open_folder", "folder", bool(single))
        if packages:
            menu.addSeparator()
            action = menu.addAction(icon("folder", self.colors["text"], 32), "Rename package…")
            action.triggered.connect(lambda: self.contextAction.emit("rename_package", packages))
        menu.exec(self.viewport().mapToGlobal(position))

    def _header_menu(self, position) -> None:
        menu = QMenu(self)
        for column, label in enumerate(HEADERS):
            entry = menu.addAction(label)
            entry.setCheckable(True)
            entry.setChecked(not self.header().isSectionHidden(column))
            entry.triggered.connect(
                lambda checked, col=column: self.header().setSectionHidden(col, not checked)
            )
        menu.addSeparator()
        reset = menu.addAction("Reset columns")
        reset.triggered.connect(self.reset_columns)
        menu.exec(self.header().mapToGlobal(position))

    def reset_columns(self) -> None:
        for column, width in COLUMN_WIDTHS.items():
            self.header().showSection(column)
            self.header().resizeSection(column, width)

    def _on_double_click(self, item: QTreeWidgetItem, _column: int) -> None:
        data = item.data(COL_FILE, KIND_ROLE)
        if isinstance(data, tuple) and data[0] == "link":
            found = self.manager.lookup(data[1])
            if found and found[1].state in (State.FINISHED, State.SKIPPED,
                                            State.UNVERIFIED):
                self.openItem.emit(data[1])

    # ------------------------------------------------------------------ drag & drop
    def dragEnterEvent(self, event) -> None:  # noqa: N802
        if event.mimeData().hasUrls() or event.mimeData().hasText():
            event.acceptProposedAction()

    def dragMoveEvent(self, event) -> None:  # noqa: N802
        if event.mimeData().hasUrls() or event.mimeData().hasText():
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:  # noqa: N802
        urls = self._urls_from_mime(event.mimeData())
        if urls:
            self.urlsDropped.emit(urls)
            event.acceptProposedAction()

    @staticmethod
    def _urls_from_mime(mime) -> list[str]:
        urls: list[str] = []
        if mime.hasUrls():
            for url in mime.urls():
                if url.isLocalFile():
                    urls.append(url.toLocalFile())
                elif url.scheme() in ("http", "https"):
                    urls.append(url.toString())
        elif mime.hasText():
            urls.extend(line.strip() for line in mime.text().splitlines() if line.strip())
        return urls


__all__ = ["COL_ADDED", "COL_COMMENT", "COL_CONNECTIONS", "COL_ETA", "COL_FILE",
           "COL_HOST", "COL_PROGRESS", "COL_SIZE", "COL_SPEED", "COL_STATUS",
           "COLUMN_LAYOUT_VERSION", "COLUMN_WIDTHS", "DownloadTree", "HEADERS",
           "ProgressDelegate", "SORT_ROLE", "SortItem", "link_status",
           "link_status_style"]
