"""Premium/host account storage.

Passwords are kept in the Secret Service (``secret-tool``) when it is
available, with an obfuscated local fallback so the application still works on
a bare window manager without libsecret running.
"""
from __future__ import annotations

import base64
import logging
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .config import ACCOUNTS_FILE, config_dir
from .store import read_json, write_json

log = logging.getLogger(__name__)

SECRET_SERVICE = "jdlite"


@dataclass
class Account:
    host: str
    username: str = ""
    password: str = ""
    enabled: bool = True
    premium: bool = False
    comment: str = ""

    def to_dict(self) -> dict:
        return {
            "host": self.host,
            "username": self.username,
            "password": _obfuscate(self.password) if self.password else "",
            "enabled": self.enabled,
            "premium": self.premium,
            "comment": self.comment,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Account":
        return cls(
            host=str(data.get("host") or ""),
            username=str(data.get("username") or ""),
            password=_deobfuscate(str(data.get("password") or "")),
            enabled=bool(data.get("enabled", True)),
            premium=bool(data.get("premium", False)),
            comment=str(data.get("comment") or ""),
        )


def _obfuscate(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _deobfuscate(text: str) -> str:
    try:
        return base64.b64decode(text.encode("ascii")).decode("utf-8")
    except (ValueError, UnicodeError):
        return ""


class SecretService:
    """Thin wrapper over ``secret-tool`` (libsecret)."""

    def __init__(self) -> None:
        self.executable = shutil.which("secret-tool")

    @property
    def available(self) -> bool:
        return bool(self.executable)

    def store(self, key: str, value: str) -> bool:
        if not self.executable:
            return False
        try:
            subprocess.run(
                [self.executable, "store", "--label", f"JDLite account {key}",
                 "service", SECRET_SERVICE, "account", key],
                input=value.encode("utf-8"), capture_output=True, check=True, timeout=10,
            )
            return True
        except (OSError, subprocess.SubprocessError):
            return False

    def lookup(self, key: str) -> str:
        if not self.executable:
            return ""
        try:
            completed = subprocess.run(
                [self.executable, "lookup", "service", SECRET_SERVICE, "account", key],
                capture_output=True, text=True, timeout=10, check=False,
            )
            return completed.stdout.strip() if completed.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            return ""

    def delete(self, key: str) -> None:
        if not self.executable:
            return
        try:
            subprocess.run(
                [self.executable, "clear", "service", SECRET_SERVICE, "account", key],
                capture_output=True, timeout=10, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass


class AccountStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or (config_dir() / ACCOUNTS_FILE)
        self.secrets = SecretService()
        self.accounts: list[Account] = []
        self.load()

    # ------------------------------------------------------------------ io
    def load(self) -> None:
        data = read_json(self.path, [])
        accounts: list[Account] = []
        if isinstance(data, list):
            for item in data:
                if not isinstance(item, dict) or not item.get("host"):
                    continue
                account = Account.from_dict(item)
                if self.secrets.available:
                    stored = self.secrets.lookup(account.host)
                    if stored:
                        account.password = stored
                accounts.append(account)
        self.accounts = accounts

    def save(self) -> None:
        payload = []
        for account in self.accounts:
            data = account.to_dict()
            if account.password and self.secrets.available:
                # Only drop the on-disk copy once the password really is in the
                # keyring; a locked or missing Secret Service must not lose it.
                if self.secrets.store(account.host, account.password):
                    data["password"] = ""
            payload.append(data)
        write_json(self.path, payload)

    # ------------------------------------------------------------------ lookup
    def for_host(self, host: str) -> Account | None:
        host = _normalize_host(host)
        if not host:
            return None
        for account in self.accounts:
            pattern = _normalize_host(account.host)
            if not account.enabled or not pattern:
                continue
            if host == pattern or host.endswith("." + pattern):
                return account
        return None

    def add(self, account: Account) -> None:
        self.accounts = [item for item in self.accounts if item.host.lower() != account.host.lower()]
        self.accounts.append(account)
        self.save()

    def remove(self, host: str) -> None:
        self.accounts = [item for item in self.accounts if item.host.lower() != host.lower()]
        self.save()
        if self.secrets.available:
            self.secrets.delete(host)


def _normalize_host(value: str) -> str:
    """Reduce a URL, host or ``*.domain`` pattern to a bare lower-case host."""
    value = (value or "").strip().lower()
    if "://" in value:
        value = urlsplit(value).hostname or ""
    elif "/" in value:
        value = value.split("/", 1)[0]
    value = value.strip().strip(".")
    if value.startswith("*."):
        value = value[2:]
    if value.startswith("www."):
        value = value[4:]
    return value


def auth_headers_for(account: Account | None) -> dict[str, str]:
    if not account or not account.username:
        return {}
    token = base64.b64encode(f"{account.username}:{account.password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


__all__ = ["Account", "AccountStore", "SecretService", "auth_headers_for"]
