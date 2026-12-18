"""Tiny SQLite store: allowed users, logged-in accounts (encrypted sessions), per-user settings."""
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id  INTEGER PRIMARY KEY,
    added_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS accounts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id    INTEGER NOT NULL,
    tg_id       INTEGER NOT NULL UNIQUE,
    phone       TEXT,
    name        TEXT,
    session_enc TEXT NOT NULL,
    balance     INTEGER,
    balance_at  REAL,
    status      TEXT NOT NULL DEFAULT 'ok',
    created_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_accounts_owner ON accounts(owner_id);
CREATE TABLE IF NOT EXISTS settings (
    user_id INTEGER NOT NULL,
    key     TEXT NOT NULL,
    value   TEXT,
    PRIMARY KEY (user_id, key)
);
"""


@dataclass
class Account:
    id: int
    owner_id: int
    tg_id: int
    phone: str | None
    name: str | None
    session_enc: str
    balance: int | None
    balance_at: float | None
    status: str

    @property
    def label(self) -> str:
        return f"{self.name or 'Account'} #{self.id}"


def _acc(row: sqlite3.Row | None) -> Account | None:
    if row is None:
        return None
    return Account(
        id=row["id"], owner_id=row["owner_id"], tg_id=row["tg_id"], phone=row["phone"],
        name=row["name"], session_enc=row["session_enc"], balance=row["balance"],
        balance_at=row["balance_at"], status=row["status"],
    )


class DB:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    # ---- users -------------------------------------------------------
    def list_users(self) -> list[int]:
        return [r["user_id"] for r in self.conn.execute("SELECT user_id FROM users ORDER BY added_at")]

    def is_user(self, user_id: int) -> bool:
        return self.conn.execute("SELECT 1 FROM users WHERE user_id=?", (user_id,)).fetchone() is not None

    def add_user(self, user_id: int) -> None:
        self.conn.execute("INSERT OR IGNORE INTO users(user_id, added_at) VALUES (?,?)", (user_id, time.time()))
        self.conn.commit()

    def remove_user(self, user_id: int) -> None:
        self.conn.execute("DELETE FROM users WHERE user_id=?", (user_id,))
        self.conn.commit()

    # ---- accounts ----------------------------------------------------
    def get_account(self, acc_id: int) -> Account | None:
        return _acc(self.conn.execute("SELECT * FROM accounts WHERE id=?", (acc_id,)).fetchone())

    def get_account_by_tg(self, tg_id: int) -> Account | None:
        return _acc(self.conn.execute("SELECT * FROM accounts WHERE tg_id=?", (tg_id,)).fetchone())

    def list_accounts(self, owner_id: int | None = None) -> list[Account]:
        if owner_id is None:
            rows = self.conn.execute("SELECT * FROM accounts ORDER BY id")
        else:
            rows = self.conn.execute("SELECT * FROM accounts WHERE owner_id=? ORDER BY id", (owner_id,))
        return [_acc(r) for r in rows]

    def upsert_account(self, owner_id: int, tg_id: int, phone: str, name: str, session_enc: str) -> int:
        existing = self.get_account_by_tg(tg_id)
        if existing:
            self.conn.execute(
                "UPDATE accounts SET phone=?, name=?, session_enc=?, status='ok' WHERE id=?",
                (phone, name, session_enc, existing.id),
            )
            self.conn.commit()
            return existing.id
        cur = self.conn.execute(
            "INSERT INTO accounts(owner_id, tg_id, phone, name, session_enc, created_at) VALUES (?,?,?,?,?,?)",
            (owner_id, tg_id, phone, name, session_enc, time.time()),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def update_session(self, acc_id: int, session_enc: str) -> None:
        self.conn.execute("UPDATE accounts SET session_enc=? WHERE id=?", (session_enc, acc_id))
        self.conn.commit()

    def set_balance(self, acc_id: int, balance: int) -> None:
        self.conn.execute("UPDATE accounts SET balance=?, balance_at=? WHERE id=?", (balance, time.time(), acc_id))
        self.conn.commit()

    def set_status(self, acc_id: int, status: str) -> None:
        self.conn.execute("UPDATE accounts SET status=? WHERE id=?", (status, acc_id))
        self.conn.commit()

    def delete_account(self, acc_id: int) -> None:
        self.conn.execute("DELETE FROM accounts WHERE id=?", (acc_id,))
        self.conn.commit()

    # ---- settings ----------------------------------------------------
    def get_setting(self, user_id: int, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM settings WHERE user_id=? AND key=?", (user_id, key)).fetchone()
        return row["value"] if row else None

    def set_setting(self, user_id: int, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO settings(user_id, key, value) VALUES (?,?,?) "
            "ON CONFLICT(user_id, key) DO UPDATE SET value=excluded.value",
            (user_id, key, value),
        )
        self.conn.commit()

    # ---- backup ------------------------------------------------------
    def backup_to(self, dest: Path) -> None:
        out = sqlite3.connect(dest)
        try:
            self.conn.backup(out)
        finally:
            out.close()
