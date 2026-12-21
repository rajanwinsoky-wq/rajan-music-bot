"""SQLite storage. Secrets are encrypted with a key derived from BOT_TOKEN."""
import base64
import hashlib
import os
import sqlite3
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken


class DB:
    def __init__(self, path: Path, secret: str):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, isolation_level=None)
        os.chmod(path, 0o600)
        self.conn.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        self.conn.execute("CREATE TABLE IF NOT EXISTS chats (id INTEGER PRIMARY KEY, title TEXT NOT NULL)")
        salt = self.get("salt")
        if not salt:
            salt = os.urandom(16).hex()
            self.set("salt", salt)
        key = hashlib.pbkdf2_hmac("sha256", secret.encode(), bytes.fromhex(salt), 200_000)
        self.fernet = Fernet(base64.urlsafe_b64encode(key))

    def get(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def set(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO settings VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value)
        )

    def delete(self, *keys: str) -> None:
        self.conn.executemany("DELETE FROM settings WHERE key=?", [(k,) for k in keys])

    def get_secret(self, key: str) -> str | None:
        value = self.get(key)
        if value is None:
            return None
        try:
            return self.fernet.decrypt(value.encode()).decode()
        except InvalidToken:  # BOT_TOKEN changed
            return None

    def set_secret(self, key: str, value: str) -> None:
        self.set(key, self.fernet.encrypt(value.encode()).decode())

    def add_chat(self, chat_id: int, title: str) -> None:
        self.conn.execute(
            "INSERT INTO chats VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET title=excluded.title", (chat_id, title)
        )

    def chats(self) -> list[tuple[int, str]]:
        return self.conn.execute("SELECT id, title FROM chats ORDER BY title").fetchall()
