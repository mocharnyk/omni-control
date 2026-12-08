# SQLite storage. Small, single-process, WAL. Plaintext secrets are never stored here.
import json
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    created_at REAL NOT NULL,
    last_login_at REAL
);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    csrf_token TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS groups (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    enabled INTEGER NOT NULL DEFAULT 1,
    overrides_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    address TEXT NOT NULL UNIQUE,
    enabled INTEGER NOT NULL DEFAULT 1,
    group_id INTEGER REFERENCES groups(id) ON DELETE SET NULL,
    position INTEGER NOT NULL DEFAULT 0,
    privkey_enc TEXT NOT NULL,
    proxy_enc TEXT,
    proxy_display TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS account_state (
    account_id INTEGER PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
    registered INTEGER,
    balance TEXT,
    positions_json TEXT NOT NULL DEFAULT '[]',
    unrealized_pnl TEXT,
    realized_pnl TEXT,
    volume TEXT,
    points TEXT,
    last_sync REAL,
    last_error TEXT,
    last_error_at REAL,
    proxy_status TEXT,
    proxy_ip TEXT,
    proxy_latency_ms INTEGER,
    proxy_error TEXT,
    proxy_checked_at REAL,
    profile_synced_at REAL
);

CREATE TABLE IF NOT EXISTS workers (
    group_id INTEGER PRIMARY KEY REFERENCES groups(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'stopped',
    desired TEXT NOT NULL DEFAULT 'stopped',
    pid INTEGER,
    started_at REAL,
    stopped_at REAL,
    exit_code INTEGER,
    last_error TEXT,
    last_error_at REAL,
    last_success TEXT,
    last_success_at REAL,
    restart_count INTEGER NOT NULL DEFAULT 0,
    config_hash TEXT
);

CREATE TABLE IF NOT EXISTS config_versions (
    id INTEGER PRIMARY KEY,
    created_at REAL NOT NULL,
    author TEXT,
    note TEXT,
    strategy_json TEXT NOT NULL,
    groups_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    account TEXT,
    worker TEXT,
    level TEXT NOT NULL,
    event TEXT NOT NULL,
    message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);

CREATE TABLE IF NOT EXISTS metrics (
    ts REAL NOT NULL,
    account_id INTEGER NOT NULL,
    balance TEXT,
    unrealized_pnl TEXT,
    flat INTEGER  -- 1: no open positions (balance = money only), NULL before 03.11
);
CREATE INDEX IF NOT EXISTS metrics_ts ON metrics(ts);
"""


class Database:
    def __init__(self, path: Path | str):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        # one connection is shared by the event loop and FastAPI's threadpool: serialize every use of it,
        # otherwise concurrent cursors corrupt each other (InterfaceError, rows with None columns)
        self.lock = threading.RLock()
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        if self.path != ":memory:":
            self.conn.execute("PRAGMA journal_mode = WAL")
            self.conn.execute("PRAGMA busy_timeout = 5000")
        self.conn.executescript(SCHEMA)
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(metrics)")}
        if "flat" not in cols:  # added 2026-11-03
            self.conn.execute("ALTER TABLE metrics ADD COLUMN flat INTEGER")
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(account_state)")}
        if cols and "referral_json" not in cols:  # added 2026-11-26
            self.conn.execute("ALTER TABLE account_state ADD COLUMN referral_json TEXT")

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self.lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self.conn
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
            else:
                self.conn.execute("COMMIT")

    def one(self, sql: str, params: tuple | dict = ()) -> dict[str, Any] | None:
        with self.lock:
            row = self.conn.execute(sql, params).fetchone()
        return dict(row) if row else None

    def all(self, sql: str, params: tuple | dict = ()) -> list[dict[str, Any]]:
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def run(self, sql: str, params: tuple | dict = ()) -> sqlite3.Cursor:
        with self.lock:
            return self.conn.execute(sql, params)

    def healthy(self) -> bool:
        try:
            with self.lock:
                return self.conn.execute("SELECT 1").fetchone()[0] == 1
        except sqlite3.Error:
            return False

    # Settings key/value (JSON values)

    def get_setting(self, key: str, default: Any = None) -> Any:
        row = self.one("SELECT value FROM settings WHERE key = ?", (key,))
        return json.loads(row["value"]) if row else default

    def set_setting(self, key: str, value: Any) -> None:
        self.run(
            "INSERT INTO settings(key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (key, json.dumps(value), time.time()),
        )

    def delete_setting(self, key: str) -> None:
        self.run("DELETE FROM settings WHERE key = ?", (key,))
