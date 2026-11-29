"""SQLite metadata store: the single source of truth for live sandboxes."""

from __future__ import annotations

import os
import sqlite3
import threading
from typing import Iterator, Optional

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sandboxes (
    id              TEXT PRIMARY KEY,
    name            TEXT NOT NULL,
    container_id    TEXT NOT NULL,
    home_volume     TEXT NOT NULL,
    work_volume     TEXT NOT NULL,
    network_name    TEXT,
    created_at      INTEGER NOT NULL,
    expires_at      INTEGER NOT NULL,
    ssh_port        INTEGER,
    ssh_public_key  TEXT,
    ssh_private_key TEXT,
    share_token     TEXT,
    requested_by    TEXT,
    labels_json     TEXT,
    cpus            REAL NOT NULL,
    memory          TEXT NOT NULL,
    pids_limit      INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_expires ON sandboxes(expires_at);
"""


class Store:
    """Thread-safe thin wrapper, the FastAPI endpoints run in a thread pool."""

    def __init__(self, path: str) -> None:
        directory = os.path.dirname(path) or "."
        os.makedirs(directory, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._migrate()
            self._conn.commit()

    def _migrate(self) -> None:
        """Additive migrations so an older database keeps working."""
        columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(sandboxes)")}
        if "share_token" not in columns:
            self._conn.execute("ALTER TABLE sandboxes ADD COLUMN share_token TEXT")
        if "ssh_private_key" not in columns:
            self._conn.execute("ALTER TABLE sandboxes ADD COLUMN ssh_private_key TEXT")
        self._conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_share_token ON sandboxes(share_token)"
        )

    # -- writes ------------------------------------------------------------

    def insert(self, record: dict) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO sandboxes (
                    id, name, container_id, home_volume, work_volume, network_name,
                    created_at, expires_at, ssh_port, ssh_public_key, ssh_private_key,
                    share_token, requested_by, labels_json, cpus, memory, pids_limit
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["id"],
                    record["name"],
                    record["container_id"],
                    record["home_volume"],
                    record["work_volume"],
                    record.get("network_name"),
                    int(record["created_at"]),
                    int(record["expires_at"]),
                    record.get("ssh_port"),
                    record.get("ssh_public_key"),
                    record.get("ssh_private_key"),
                    record.get("share_token"),
                    record.get("requested_by"),
                    record.get("labels_json"),
                    float(record["cpus"]),
                    record["memory"],
                    int(record["pids_limit"]),
                ),
            )
            self._conn.commit()

    def delete(self, sandbox_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM sandboxes WHERE id = ?", (sandbox_id,))
            self._conn.commit()

    def update_expires(self, sandbox_id: str, expires_at: int) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE sandboxes SET expires_at = ? WHERE id = ?", (int(expires_at), sandbox_id)
            )
            self._conn.commit()

    def update_share_token(self, sandbox_id: str, token: Optional[str]) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE sandboxes SET share_token = ? WHERE id = ?", (token, sandbox_id)
            )
            self._conn.commit()

    def get_by_share_token(self, token: str) -> Optional[dict]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sandboxes WHERE share_token = ?", (token,)
            ).fetchone()
        return dict(row) if row else None

    def update_ssh_key(self, sandbox_id: str, public_key: str, private_key: Optional[str] = None) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE sandboxes SET ssh_public_key = ?, ssh_private_key = ? WHERE id = ?",
                (public_key, private_key, sandbox_id),
            )
            self._conn.commit()

    # -- reads -------------------------------------------------------------

    def get(self, sandbox_id: str) -> Optional[dict]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sandboxes WHERE id = ?", (sandbox_id,)
            ).fetchone()
        return dict(row) if row else None

    def list(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM sandboxes ORDER BY created_at").fetchall()
        return [dict(r) for r in rows]

    def expired(self, now: float) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM sandboxes WHERE expires_at > 0 AND expires_at <= ? ORDER BY expires_at", (int(now),)
            ).fetchall()
        return [dict(r) for r in rows]

    def count(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS n FROM sandboxes").fetchone()
        return int(row["n"])

    def __iter__(self) -> Iterator[dict]:
        return iter(self.list())
