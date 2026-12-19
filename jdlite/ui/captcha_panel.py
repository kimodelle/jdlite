"""The Captcha hand-off dock: queue, browser opening and session import.

The panel is deliberately modeless: a challenge can arrive while the user is
working elsewhere in JDLite, and the queue must stay visible.  It owns no
network or model logic; the window connects its signals to the manager.
"""
from __future__ import annotations

from pathlib import Path

from PyQt6.QtCore import Qt, pyqtSignal

from ..captcha import MAX_SESSION_TEXT, captcha_response_field
from PyQt6.QtWidgets import (
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)




class CaptchaPanel(QWidget):
    """Queue of challenged links plus the session paste box."""

    openRequested = pyqtSignal(str)
    resumeRequested = pyqtSignal(str, str)
    passwordRequested = pyqtSignal(str, str)
    skipRequested = pyqtSignal(str)

    def __init__(self, colors: dict[str, str], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._colors = colors
        self._entries: dict[str, object] = {}
        self._uids: list[str] = []
        self._mode_uid = ""

        root = QVBoxLayout(self)
        root.setContentsMargins(8, 6, 8, 6)
        root.setSpacing(5)

        self.title = QLabel("Captcha and password hand-off")
        self.title.setProperty("heading", True)
        root.addWidget(self.title)
        self.hint = QLabel(
            "Challenged and password-protected downloads wait here. For an "
            "hCaptcha page, tick the checkbox in the JDLite browser window: "
            "the token and cookies are captured and the download resumes "
            "automatically. Without the embedded browser, solve it in your "
            "system browser and paste its cookies, or paste the widget "
            "response token when one is asked for. Enter a file password in "
            "its own field. The queue keeps the links in order."
        )
        self.hint.setProperty("dim", True)
        self.hint.setWordWrap(True)
        root.addWidget(self.hint)

        body = QHBoxLayout()
        body.setSpacing(8)
        self.list = QListWidget()
        self.list.setObjectName("captcha-list")
        self.list.setMinimumWidth(260)
        self.list.setMaximumHeight(110)
        self.list.currentRowChanged.connect(self._selection_changed)
        body.addWidget(self.list, 1)

        side = QVBoxLayout()
        side.setSpacing(4)
        self.detail = QLabel("No challenge selected")
        self.detail.setProperty("dim", True)
        self.detail.setWordWrap(True)
        self.detail.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        self.detail.setMinimumWidth(360)
        side.addWidget(self.detail)

        self.session = QPlainTextEdit()
        self.session.setObjectName("captcha-session")
        self.session.setPlaceholderText(
            "session=…; other=…    (or load a Netscape cookies.txt)")
        self.session.setFixedHeight(54)
        self.session.setTabChangesFocus(True)
        side.addWidget(self.session)

        self.token_row = QWidget()
        token_layout = QHBoxLayout(self.token_row)
        token_layout.setContentsMargins(0, 0, 0, 0)
        token_layout.setSpacing(6)
        self.token_label = QLabel("Captcha token")
        token_layout.addWidget(self.token_label)
        self.token_edit = QLineEdit()
        self.token_edit.setObjectName("captcha-token")
        self.token_edit.setPlaceholderText(
            "Paste the response token field value from the solved page")
        self.token_edit.returnPressed.connect(self._resume)
        token_layout.addWidget(self.token_edit, 1)
        side.addWidget(self.token_row)

        self.password_row = QWidget()
        password_layout = QHBoxLayout(self.password_row)
        password_layout.setContentsMargins(0, 0, 0, 0)
        password_layout.setSpacing(6)
        self.password_label = QLabel("File password")
        password_layout.addWidget(self.password_label)
        self.password_edit = QLineEdit()
        self.password_edit.setObjectName("password-value")
        self.password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.password_edit.setPlaceholderText("Enter the password for this file")
        self.password_edit.returnPressed.connect(self._submit_password)
        password_layout.addWidget(self.password_edit, 1)
        self.password_button = QPushButton("Send password")
        self.password_button.setObjectName("password-send")
        self.password_button.setProperty("accent", True)
        self.password_button.clicked.connect(self._submit_password)
        password_layout.addWidget(self.password_button)
        side.addWidget(self.password_row)

        buttons = QHBoxLayout()
        buttons.setSpacing(6)
        self.open_button = QPushButton("Open in browser")
        self.open_button.setObjectName("captcha-open")
        self.open_button.clicked.connect(self._open)
        buttons.addWidget(self.open_button)
        self.load_button = QPushButton("Load cookies.txt…")
        self.load_button.setObjectName("captcha-load")
        self.load_button.clicked.connect(self._load_file)
        buttons.addWidget(self.load_button)
        self.resume_button = QPushButton("Import && resume")
        self.resume_button.setObjectName("captcha-resume")
        self.resume_button.setProperty("accent", True)
        self.resume_button.clicked.connect(self._resume)
        buttons.addWidget(self.resume_button)
        self.skip_button = QPushButton("Skip")
        self.skip_button.setObjectName("captcha-skip")
        self.skip_button.setProperty("flat", True)
        self.skip_button.clicked.connect(self._skip)
        buttons.addWidget(self.skip_button)
        buttons.addStretch(1)
        side.addLayout(buttons)

        self.message = QLabel("")
        self.message.setObjectName("captcha-message")
        self.message.setWordWrap(True)
        side.addWidget(self.message)
        body.addLayout(side, 2)
        root.addLayout(body)

        self.password_row.setVisible(False)
        self.token_row.setVisible(False)
        self.set_challenges([])

    # ------------------------------------------------------------------ data
    def set_colors(self, colors: dict[str, str]) -> None:
        self._colors = colors
        self.message.setStyleSheet("")

    def set_challenges(self, entries) -> None:
        selected = self.selected_uid()
        self._entries = {entry.uid: entry for entry in entries}
        self._uids = [entry.uid for entry in entries]
        self.list.blockSignals(True)
        self.list.clear()
        for entry in entries:
            label = f"{entry.name} — {entry.reason}"
            if entry.opened:
                label += "  (browser opened)"
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, entry.uid)
            item.setToolTip(
                f"{entry.url}\n{entry.reason}\n"
                + ("Browser opened" if entry.opened else "Waiting for the browser"))
            self.list.addItem(item)
        if entries:
            row = self._uids.index(selected) if selected in self._uids else 0
            self.list.setCurrentRow(row)
        else:
            self.list.setCurrentRow(-1)
        self.list.blockSignals(False)
        count = len(entries)
        self.title.setText(
            f"{count} hand-off{'s' if count != 1 else ''} waiting"
            if count else "Nothing waiting")
        self._selection_changed(self.list.currentRow())

    def selected_uid(self) -> str:
        item = self.list.currentItem()
        if item is None:
            return ""
        value = item.data(Qt.ItemDataRole.UserRole)
        return str(value or "")

    def select_challenge(self, uid: str) -> bool:
        """Show the queue entry a row action or auto-open just targeted."""
        try:
            row = self._uids.index(uid)
        except ValueError:
            return False
        self.list.setCurrentRow(row)
        item = self.list.item(row)
        if item is not None:
            self.list.scrollToItem(item)
        return True

    def clear_session(self) -> None:
        self.session.clear()

    def clear_password(self) -> None:
        self.password_edit.clear()

    def clear_token(self) -> None:
        self.token_edit.clear()

    def set_message(self, text: str, *, error: bool = False) -> None:
        color = self._colors["negative"] if error else self._colors["positive"]
        self.message.setStyleSheet(f"color: {color};")
        self.message.setText(text)

    # ------------------------------------------------------------------ actions
    def _password_selected(self) -> bool:
        entry = self._entries.get(self.selected_uid())
        return entry is not None and getattr(entry, "kind", "captcha") == "password"

    def _selection_changed(self, _row: int) -> None:
        uid = self.selected_uid()
        entry = self._entries.get(uid)
        password = self._password_selected()
        if self._mode_uid != uid:
            # Never carry one file's password or one-use token over to the
            # next queue entry.
            self.password_edit.clear()
            self.token_edit.clear()
            self._mode_uid = uid
        field = "" if entry is None or password else captcha_response_field(
            getattr(entry, "provider", ""))
        self.token_row.setVisible(bool(field))
        if field:
            self.token_field = field
            self.token_label.setText(f"{getattr(entry, 'provider', '')} token")
            self.token_edit.setPlaceholderText(
                f"Paste the {field} value from the solved page")
        self.password_row.setVisible(password)
        self.session.setVisible(not password)
        self.load_button.setVisible(not password)
        self.resume_button.setVisible(not password)
        if entry is None:
            self.detail.setText("No hand-off selected")
        elif password:
            self.detail.setText(
                f"{entry.name}\n{entry.url}\n{entry.reason} · "
                "enter the file password")
        else:
            state = "Browser opened" if entry.opened else "Browser not opened yet"
            extra = (f"\nPaste cookies and/or the {field} value after solving."
                     if field else "")
            self.detail.setText(
                f"{entry.name}\n{entry.url}\n{entry.reason} · {state}{extra}")
        self._update_buttons()

    def _update_buttons(self) -> None:
        enabled = bool(self.selected_uid())
        password = self._password_selected()
        self.open_button.setEnabled(enabled)
        self.resume_button.setEnabled(enabled and not password)
        self.password_button.setEnabled(enabled and password)
        self.skip_button.setEnabled(enabled)

    def _open(self) -> None:
        uid = self.selected_uid()
        if uid:
            self.openRequested.emit(uid)

    def _resume(self) -> None:
        uid = self.selected_uid()
        if not uid:
            return
        if self._password_selected():
            self.set_message("Enter the file password, not session cookies.",
                             error=True)
            return
        session_text = self.session.toPlainText()
        token = self.token_edit.text().strip()
        if not session_text.strip() and not token:
            self.set_message("Paste the session cookies or a captcha token first.",
                             error=True)
            return
        combined = session_text
        if token:
            entry = self._entries.get(uid)
            field = (captcha_response_field(getattr(entry, "provider", ""))
                     or "h-captcha-response")
            token_line = f"{field}={token}"
            combined = (session_text.rstrip() + "\n" + token_line
                        if session_text.strip() else token_line)
        self.resumeRequested.emit(uid, combined)

    def _submit_password(self) -> None:
        uid = self.selected_uid()
        if not uid:
            return
        value = self.password_edit.text()
        if not value.strip():
            self.set_message("Enter the file password.", error=True)
            return
        self.passwordRequested.emit(uid, value)

    def _skip(self) -> None:
        uid = self.selected_uid()
        if uid:
            self.skipRequested.emit(uid)

    def _load_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Load cookies", "",
            "Cookie files (*.txt *.cookies);;All files (*)")
        if not path:
            return
        try:
            data = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            self.set_message(f"Could not read that file: {exc}", error=True)
            return
        if len(data) > MAX_SESSION_TEXT:
            self.set_message("That cookie file is too large.", error=True)
            return
        self.session.setPlainText(data)
        self.set_message("")
