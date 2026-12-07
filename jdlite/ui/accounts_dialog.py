"""Host account manager (JDownloader's premium accounts, simplified)."""
from __future__ import annotations

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from ..accounts import Account, AccountStore


class AccountEditDialog(QDialog):
    def __init__(self, account: Account, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Account")
        self.resize(420, 260)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.host = QLineEdit(account.host)
        self.host.setPlaceholderText("example.com")
        self.username = QLineEdit(account.username)
        self.password = QLineEdit(account.password)
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        self.password.setPlaceholderText("Basic auth / host password")
        self.premium = QCheckBox("Premium account")
        self.premium.setChecked(account.premium)
        self.enabled = QCheckBox("Enabled")
        self.enabled.setChecked(account.enabled)
        self.comment = QLineEdit(account.comment)
        form.addRow("Host", self.host)
        form.addRow("Username", self.username)
        form.addRow("Password", self.password)
        form.addRow("", self.premium)
        form.addRow("", self.enabled)
        form.addRow("Comment", self.comment)
        layout.addLayout(form)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def account(self) -> Account:
        return Account(
            host=self.host.text().strip(),
            username=self.username.text().strip(),
            password=self.password.text(),
            premium=self.premium.isChecked(),
            enabled=self.enabled.isChecked(),
            comment=self.comment.text().strip(),
        )


class AccountsDialog(QDialog):
    def __init__(self, store: AccountStore, parent=None) -> None:
        super().__init__(parent)
        self.store = store
        self.setWindowTitle("Accounts")
        self.resize(680, 420)

        layout = QVBoxLayout(self)
        intro = QLabel(
            "Credentials are used for HTTP basic authentication and are handed to "
            "yt-dlp for media sites. They are stored in the system keyring when "
            "<code>secret-tool</code> is available."
        )
        intro.setWordWrap(True)
        intro.setProperty("dim", True)
        layout.addWidget(intro)

        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["Host", "Username", "Password", "Premium", "Enabled"])
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        self.table.doubleClicked.connect(lambda *_: self.edit_selected())
        layout.addWidget(self.table, 1)

        buttons_row = QHBoxLayout()
        add = QPushButton("Add…")
        add.clicked.connect(self.add_account)
        edit = QPushButton("Edit…")
        edit.clicked.connect(self.edit_selected)
        remove = QPushButton("Remove")
        remove.clicked.connect(self.remove_selected)
        buttons_row.addWidget(add)
        buttons_row.addWidget(edit)
        buttons_row.addWidget(remove)
        buttons_row.addStretch(1)
        if not store.secrets.available:
            warning = QLabel("secret-tool not found — passwords are stored obfuscated in "
                             "~/.config/jdlite/accounts.json")
            warning.setProperty("dim", True)
            buttons_row.addWidget(warning)
        layout.addLayout(buttons_row)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._refresh()

    # ------------------------------------------------------------------ table
    def _refresh(self) -> None:
        self.table.setRowCount(len(self.store.accounts))
        for row, account in enumerate(self.store.accounts):
            values = [account.host, account.username,
                      "•" * min(10, len(account.password)) if account.password else "",
                      "yes" if account.premium else "", "yes" if account.enabled else "no"]
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                if column == 0:
                    item.setData(Qt.ItemDataRole.UserRole, account.host)
                self.table.setItem(row, column, item)

    def _selected_index(self) -> int:
        rows = self.table.selectionModel().selectedRows() if self.table.selectionModel() else []
        return rows[0].row() if rows else -1

    def add_account(self) -> None:
        dialog = AccountEditDialog(Account(host=""), self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            account = dialog.account()
            if not account.host:
                QMessageBox.warning(self, "Account", "A host is required.")
                return
            self.store.add(account)
            self._refresh()

    def edit_selected(self) -> None:
        index = self._selected_index()
        if index < 0 or index >= len(self.store.accounts):
            return
        current = self.store.accounts[index]
        dialog = AccountEditDialog(current, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            updated = dialog.account()
            if not updated.host:
                return
            self.store.remove(current.host)
            self.store.add(updated)
            self._refresh()

    def remove_selected(self) -> None:
        index = self._selected_index()
        if index < 0 or index >= len(self.store.accounts):
            return
        account = self.store.accounts[index]
        if QMessageBox.question(self, "Remove account",
                                f"Remove the account for {account.host}?") \
                == QMessageBox.StandardButton.Yes:
            self.store.remove(account.host)
            self._refresh()


__all__ = ["AccountEditDialog", "AccountsDialog"]
