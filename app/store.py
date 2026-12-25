"""SQLite metadata store: the single source of truth for live sandboxes."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from typing import Iterator, Optional

from . import config

def hash_share_token(token: Optional[str]) -> Optional[str]:
    """Share tokens are stored hashed: a leaked database no longer opens shells."""
    if not token:
        return None
    return "sha256:" + hashlib.sha256(token.encode()).hexdigest()


ENC_PREFIX = "enc:v1:"


def _fernet():
    """AES keys derived from SANDBOX_SECRET_KEY; None keeps legacy plaintext.

    `cryptography` is imported here rather than at module scope: it is the
    heaviest wheel in the image, and a manager that never seals a secret (no
    SANDBOX_SECRET_KEY) never needs it.
    """
    key = (config.SECRET_KEY or "").strip()
    if not key:
        return None
    from cryptography.fernet import Fernet

    digest = hashlib.sha256(key.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def seal_secret(value: Optional[str]) -> Optional[str]:
    if not value or value.startswith(ENC_PREFIX):
        return value
    f = _fernet()
    return value if f is None else ENC_PREFIX + f.encrypt(value.encode()).decode()


def open_secret(value: Optional[str]) -> Optional[str]:
    if not value or not value.startswith(ENC_PREFIX):
        return value
    f = _fernet()
    if f is None:
        raise RuntimeError("SANDBOX_SECRET_KEY is required to read this sandbox record")
    return f.decrypt(value[len(ENC_PREFIX):].encode()).decode()


def status_bounds(value: str) -> tuple[int, int]:
    """Turn ``404`` or ``4xx`` into an inclusive status range.

    The console filters the audit view by kind of answer ("show me the failures"),
    and a range keeps that a single indexed comparison instead of a LIKE.
    """
    text = str(value).strip().lower()
    if len(text) == 3 and text[1:] == "xx" and text[0] in "12345":
        low = int(text[0]) * 100
        return low, low + 99
    if text.isdigit() and len(text) == 3:
        code = int(text)
        return code, code
    raise ValueError(f"status must be a 3 digit code or a class like 4xx, got {value!r}")


# 1.12.0：单表旁路导出的白名单。表名会从 URL 进来，所以这里是唯一的口子。
EXPORT_TABLES = ("sandboxes", "snapshots", "trash", "jobs", "api_keys", "shares", "audit")

_SCHEMA = """CREATE TABLE IF NOT EXISTS sandboxes (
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
    share_expires_at INTEGER,              -- NULL = never expires (legacy)
    share_scope     TEXT,                  -- read | exec
    requested_by    TEXT,
    labels_json     TEXT,
    cpus            REAL NOT NULL,
    memory          TEXT NOT NULL,
    pids_limit      INTEGER NOT NULL,
    image           TEXT,
    template        TEXT,
    owner           TEXT,                  -- principal label that created it
    last_activity   INTEGER,               -- last exec/file/terminal touch
    idle_stopped_at INTEGER,               -- when we stopped it for being idle
    note            TEXT                   -- operator's one-line reminder
);
CREATE INDEX IF NOT EXISTS idx_expires ON sandboxes(expires_at);

CREATE TABLE IF NOT EXISTS api_keys (
    id           TEXT PRIMARY KEY,
    label        TEXT NOT NULL,
    hash         TEXT NOT NULL UNIQUE,
    prefix       TEXT NOT NULL,
    scope        TEXT NOT NULL,            -- read | write | admin
    created_at   INTEGER NOT NULL,
    last_used_at INTEGER,
    revoked_at   INTEGER,
    max_sandboxes INTEGER,                 -- NULL / 0 = no per-key cap
    max_ttl      INTEGER,                  -- seconds; NULL / 0 = no cap
    rpm          INTEGER                   -- requests per minute; NULL / 0 = no cap
);

CREATE TABLE IF NOT EXISTS shares (
    id          TEXT PRIMARY KEY,          -- short public id, used by the console
    sandbox_id  TEXT NOT NULL,
    token_hash  TEXT NOT NULL UNIQUE,      -- sha256 of the link token; never the token
    token_hint  TEXT NOT NULL,             -- first 8 chars, display only
    scope       TEXT NOT NULL,             -- read | exec
    label       TEXT,                      -- "给张三看的" — why this link exists
    created_at  INTEGER NOT NULL,
    expires_at  INTEGER,                   -- NULL = never expires
    revoked_at  INTEGER,                   -- set on revoke; the row stays as history
    created_by  TEXT
);
CREATE INDEX IF NOT EXISTS idx_shares_sandbox ON shares(sandbox_id, created_at DESC);

CREATE TABLE IF NOT EXISTS audit (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      INTEGER NOT NULL,
    actor   TEXT,
    key_id  TEXT,                          -- api_keys.id; NOT part of the hash chain
    scope   TEXT,
    ip      TEXT,
    req     TEXT,                          -- X-Request-Id, joins logs to audit
    method  TEXT,
    path    TEXT,
    status  INTEGER,
    ms      INTEGER,
    prev    TEXT,                          -- previous row hash (tamper-evident chain)
    hash    TEXT                           -- sha256 of this row
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit(ts);

CREATE TABLE IF NOT EXISTS snapshots (
    id         TEXT PRIMARY KEY,
    sandbox_id TEXT NOT NULL,
    label      TEXT,
    note       TEXT,                       -- 1.12.0：一句人话，"上周那版"靠它才找得回来
    created_at INTEGER NOT NULL,
    size_bytes INTEGER NOT NULL,
    path       TEXT NOT NULL,              -- local archive under the data dir
    remote     TEXT,                       -- s3://bucket/key when uploaded
    sha256     TEXT                        -- digest of the archive at creation
);
CREATE INDEX IF NOT EXISTS idx_snap_sandbox ON snapshots(sandbox_id);

-- 1.11.0 回收站：删掉一台不等于必须立刻失去它。这里存删除那一刻的整行
-- （record 是 JSON），加上删除前自动快照的 id；纪录在,就能原样建回来。
CREATE TABLE IF NOT EXISTS trash (
    id          TEXT PRIMARY KEY,
    sandbox_id  TEXT NOT NULL,
    name        TEXT,
    deleted_at  INTEGER NOT NULL,
    snapshot_id TEXT,
    record      TEXT NOT NULL,
    restored_at INTEGER,                 -- 恢复成功后写一笔，行留着当凭据
    restored_as TEXT                     -- 恢复出来的新 id
);
CREATE INDEX IF NOT EXISTS idx_trash_deleted ON trash(deleted_at);

CREATE TABLE IF NOT EXISTS jobs (
    id          TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,
    state       TEXT NOT NULL,             -- queued | running | done | failed
    created_at  REAL NOT NULL,
    started_at  REAL,
    finished_at REAL,
    result_json TEXT,
    error       TEXT,
    payload_json TEXT,                     -- kwargs to rebuild the job after a restart
    attempts    INTEGER NOT NULL DEFAULT 0 -- restarts survived / retries taken
);
"""


def _anchor_path_for(db_path: str) -> str:
    """Where the audit anchor lives; an empty string means "do not write one".

    Default is `audit.anchor` next to the database, which keeps the whole
    feature inside the volume the operator already backs up. `off` / `none` /
    `0` disable it; anything else is taken as a literal path.
    """
    value = (config.AUDIT_ANCHOR or "").strip()
    low = value.lower()
    if low in ("off", "none", "no", "0", "false"):
        return ""
    if low in ("", "on", "yes", "1", "true"):
        return os.path.join(os.path.dirname(db_path) or ".", "audit.anchor")
    return value


class Store:
    """Thread-safe thin wrapper, the FastAPI endpoints run in a thread pool."""

    def __init__(self, path: str) -> None:
        directory = os.path.dirname(path) or "."
        os.makedirs(directory, exist_ok=True)
        self._lock = threading.RLock()
        self._path = path
        self._audit_buf: list[dict] = []
        self._audit_buf_since = 0.0
        # The anchor is one line of JSON holding the newest (id, hash). It is
        # written beside the database, so an attacker who edits the table and
        # rebuilds the chain still leaves this copy behind.
        self._anchor_path = _anchor_path_for(path)
        self._anchor_written_at = 0.0
        self._anchor_last_id: Optional[int] = None
        self._anchor_errors = 0
        self._conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        # WAL keeps readers off the writer's back; synchronous=NORMAL drops the
        # per-commit fsync, which is what made every single request pay for an
        # audit insert. A few hundred ms of audit loss on power cut is acceptable
        # for an operations log.
        try:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=30000")
        except sqlite3.DatabaseError:
            pass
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
        if "image" not in columns:
            self._conn.execute("ALTER TABLE sandboxes ADD COLUMN image TEXT")
        if "template" not in columns:
            self._conn.execute("ALTER TABLE sandboxes ADD COLUMN template TEXT")
        if "owner" not in columns:
            self._conn.execute("ALTER TABLE sandboxes ADD COLUMN owner TEXT")
        if "last_activity" not in columns:
            self._conn.execute("ALTER TABLE sandboxes ADD COLUMN last_activity INTEGER")
        if "idle_stopped_at" not in columns:
            self._conn.execute("ALTER TABLE sandboxes ADD COLUMN idle_stopped_at INTEGER")
        if "note" not in columns:
            self._conn.execute("ALTER TABLE sandboxes ADD COLUMN note TEXT")
        key_columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(api_keys)")}
        for column in ("max_sandboxes", "max_ttl", "rpm"):
            if column not in key_columns:
                self._conn.execute(f"ALTER TABLE api_keys ADD COLUMN {column} INTEGER")
        self._conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_share_token ON sandboxes(share_token)"
        )
        # The per-key sandbox cap counts rows by owner on every create, and the
        # jobs panel asks for "queued or running" on every poll: both were full
        # scans that grow with the table.
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sbx_owner ON sandboxes(owner)"
        )
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_state ON jobs(state)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_created ON jobs(created_at)")
        for column in ("share_expires_at", "share_scope"):
            if column not in columns:
                self._conn.execute(f"ALTER TABLE sandboxes ADD COLUMN {column} " +
                                   ("INTEGER" if column.endswith("_at") else "TEXT"))
        snap_columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(snapshots)")}
        if "note" not in snap_columns:
            self._conn.execute("ALTER TABLE snapshots ADD COLUMN note TEXT")
        audit_columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(audit)")}
        if "req" not in audit_columns:
            self._conn.execute("ALTER TABLE audit ADD COLUMN req TEXT")
        if "key_id" not in audit_columns:
            # Additive: rows written before 1.6.8 keep NULL and are attributed by
            # their actor label instead. The hash chain does not cover this
            # column (see `_flush_audit_locked`), so old rows still verify.
            self._conn.execute("ALTER TABLE audit ADD COLUMN key_id TEXT")
        for column in ("prev", "hash"):
            if column not in audit_columns:
                self._conn.execute(f"ALTER TABLE audit ADD COLUMN {column} TEXT")
        snap_columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(snapshots)")}
        if "sha256" not in snap_columns:
            # Older rows keep NULL: "digest never recorded", not "digest matches".
            self._conn.execute("ALTER TABLE snapshots ADD COLUMN sha256 TEXT")
        job_columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(jobs)")}
        if "payload_json" not in job_columns:
            # Without the payload a queued job cannot be rebuilt after a
            # restart; the column is additive so old rows just read as NULL.
            self._conn.execute("ALTER TABLE jobs ADD COLUMN payload_json TEXT")
        if "attempts" not in job_columns:
            self._conn.execute(
                "ALTER TABLE jobs ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0"
            )
        self._audit_head = self._read_audit_head()
        # The database holds ssh keys and share-token hashes: owner-only.
        try:
            os.chmod(self._path, 0o600)
        except OSError:
            pass

    # -- writes ------------------------------------------------------------

    def insert(self, record: dict) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO sandboxes (
                    id, name, container_id, home_volume, work_volume, network_name,
                    created_at, expires_at, ssh_port, ssh_public_key, ssh_private_key,
                    share_token, share_expires_at, share_scope, requested_by, labels_json, cpus, memory, pids_limit,
                    image, template, owner, last_activity
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    seal_secret(record.get("ssh_private_key")),
                    record.get("share_token"),
                    record.get("share_expires_at"),
                    record.get("share_scope"),
                    record.get("requested_by"),
                    record.get("labels_json"),
                    float(record["cpus"]),
                    record["memory"],
                    int(record["pids_limit"]),
                    record.get("image"),
                    record.get("template"),
                    record.get("owner"),
                    int(record.get("last_activity") or record["created_at"]),
                ),
            )
            self._conn.commit()

    def quick_check(self) -> dict:
        """One read-only pass over the database for the self-check panel.

        `quick_check` is the cheap half of `integrity_check`: same page-level
        verdict, a fraction of the time, and it is meant to be run while the
        manager is serving. Nothing here writes, so calling it twice a minute is
        harmless.
        """
        with self._lock:
            try:
                verdict = [row[0] for row in self._conn.execute("PRAGMA quick_check")]
            except Exception as exc:  # noqa: BLE001 - report, never raise
                return {"ok": False, "detail": f"quick_check 失败：{exc}"}
            size = 0
            try:
                size = os.path.getsize(self._path)
            except OSError:
                size = 0
            counts = {}
            for table in ("sandboxes", "snapshots", "audit", "jobs", "api_keys"):
                try:
                    counts[table] = self._conn.execute(
                        f"SELECT COUNT(*) FROM {table}"
                    ).fetchone()[0]
                except Exception:  # noqa: BLE001 - a missing table is the answer
                    counts[table] = -1
        ok = verdict == ["ok"]
        detail = "通过" if ok else "；".join(verdict)[:200]
        return {"ok": ok, "detail": detail, "size_bytes": size, "counts": counts}

    # ------------------------------------------------------------- 回收站
    def add_trash(
        self,
        sandbox_id: str,
        record: dict,
        snapshot_id: Optional[str] = None,
        deleted_at: Optional[int] = None,
    ) -> dict:
        """Park a deleted sandbox so it can be built back from its snapshot.

        The row is the *whole* record, not a reference: the sandbox row is about
        to be deleted, and rebuilding needs the shape (cpus, memory, template,
        labels) that will no longer exist anywhere else.
        """
        row = {
            "id": secrets.token_hex(6),
            "sandbox_id": sandbox_id,
            "name": record.get("name"),
            "deleted_at": int(deleted_at or time.time()),
            "snapshot_id": snapshot_id,
            "record": dict(record),
        }
        with self._lock:
            self._conn.execute(
                "INSERT INTO trash (id, sandbox_id, name, deleted_at, snapshot_id, record)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    row["id"],
                    row["sandbox_id"],
                    row["name"],
                    row["deleted_at"],
                    row["snapshot_id"],
                    json.dumps(row["record"], ensure_ascii=False),
                ),
            )
            self._conn.commit()
        return row

    def trashes(self, limit: int = 200) -> list[dict]:
        """Newest first, restored ones left out -- the list is "what I can undo"."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, sandbox_id, name, deleted_at, snapshot_id, restored_at,"
                " restored_as FROM trash WHERE restored_at IS NULL"
                " ORDER BY deleted_at DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_trash(self, trash_id: str) -> Optional[dict]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM trash WHERE id = ?", (trash_id,)
            ).fetchone()
        if row is None:
            return None
        item = dict(row)
        try:
            item["record"] = json.loads(item["record"])
        except (TypeError, ValueError):
            item["record"] = {}
        return item

    def mark_trash_restored(self, trash_id: str, new_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE trash SET restored_at = ?, restored_as = ? WHERE id = ?",
                (int(time.time()), new_id, trash_id),
            )
            self._conn.commit()

    def drop_trash(self, trash_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM trash WHERE id = ?", (trash_id,))
            self._conn.commit()

    def prune_trash(self, keep: int) -> int:
        """Keep the newest `keep` rows; older ones are dropped.

        Two lists, not one: rows still restorable are ranked among themselves, and
        restored receipts are capped separately. Mixing them would let one restore
        push a still-undoable row out of the bin, which is the wrong thing to lose.
        Snapshots are not touched here -- snapshot retention owns those files.
        """
        gone = 0
        with self._lock:
            for state in ("restored_at IS NULL", "restored_at IS NOT NULL"):
                gone += self._conn.execute(
                    "DELETE FROM trash WHERE " + state + " AND id NOT IN ("
                    " SELECT id FROM trash WHERE " + state +
                    " ORDER BY deleted_at DESC LIMIT ?)",
                    (int(keep),),
                ).rowcount or 0
            self._conn.commit()
        return max(0, int(gone))

    def delete(self, sandbox_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM sandboxes WHERE id = ?", (sandbox_id,))
            # A deleted sandbox must not leave live links behind that 404 only
            # because the row is gone; drop them with it.
            self._conn.execute("DELETE FROM shares WHERE sandbox_id = ?", (sandbox_id,))
            self._conn.commit()

    def update_expires(self, sandbox_id: str, expires_at: int) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE sandboxes SET expires_at = ? WHERE id = ?", (int(expires_at), sandbox_id)
            )
            self._conn.commit()

    # -- jobs ----------------------------------------------------------------

    def upsert_job(self, job: dict) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO jobs (id, kind, state, created_at, started_at, finished_at, "
                "result_json, error, payload_json, attempts) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET state=excluded.state, "
                "started_at=excluded.started_at, finished_at=excluded.finished_at, "
                "result_json=excluded.result_json, error=excluded.error, "
                "payload_json=COALESCE(excluded.payload_json, jobs.payload_json), "
                "attempts=excluded.attempts",
                (
                    job["id"],
                    job["kind"],
                    job["state"],
                    float(job["created_at"]),
                    job.get("started_at"),
                    job.get("finished_at"),
                    job.get("result_json"),
                    job.get("error"),
                    job.get("payload_json"),
                    int(job.get("attempts") or 0),
                ),
            )
            self._conn.commit()

    def jobs(self, limit: int = 200) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (int(limit),)
            ).fetchall()
        return [dict(r) for r in rows]

    def jobs_unfinished(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM jobs WHERE state IN ('queued', 'running')"
            ).fetchall()
        return [dict(r) for r in rows]

    def _reader(self) -> sqlite3.Connection:
        """A connection that only reads, for long cursor walks.

        The export endpoint streams up to 100k rows. Doing that on the shared
        connection keeps a read transaction open across every request that wants
        to write audit rows, and the write side then starts failing on
        `database is locked` at the worst possible moment. A separate query-only
        connection sees the same WAL snapshot and costs one file handle.
        """
        if self._path == ":memory:":
            return self._conn
        conn = sqlite3.connect(self._path, check_same_thread=False, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("PRAGMA busy_timeout=30000")
        except sqlite3.DatabaseError:
            pass
        return conn

    def _walk(self, query: str, args: tuple, batch_size: int = 1000):
        """Yield rows in batches, closing whatever connection was opened."""
        self.flush_audit()
        conn = self._reader()
        owned = conn is not self._conn
        cursor = None
        try:
            if owned:
                cursor = conn.execute(query, args)
                while True:
                    batch = cursor.fetchmany(batch_size)
                    if not batch:
                        break
                    for row in batch:
                        yield dict(row)
                return
            while True:
                # The shared connection must not hold the cursor between
                # batches, or a write on the same thread deadlocks behind it.
                with self._lock:
                    if cursor is None:
                        cursor = self._conn.execute(query, args)
                    batch = cursor.fetchmany(batch_size)
                if not batch:
                    break
                for row in batch:
                    yield dict(row)
        finally:
            if cursor is not None:
                try:
                    cursor.close()
                except sqlite3.Error:
                    pass
            if owned:
                conn.close()

    def audit_iter(
        self,
        since: Optional[int] = None,
        until: Optional[int] = None,
        actor: Optional[str] = None,
        status: Optional[str] = None,
        req: Optional[str] = None,
        method: Optional[str] = None,
        key: Optional[str] = None,
    ):
        """Yield audit rows lazily: a 100k-row CSV must not sit in memory.

        1.9.43: it used to drop `req` on the floor, so "filter to this request id,
        then export" handed back the whole trail as a CSV.
        """
        self.flush_audit()
        where, args = self._audit_filter(actor, req, since=since, until=until, status=status,
                                         method=method, key=key)
        yield from self._walk("SELECT * FROM audit WHERE 1=1" + where + " ORDER BY id ASC",
                              tuple(args))

    def update_share_token(
        self,
        sandbox_id: str,
        token: Optional[str],
        expires_at: Optional[int] = None,
        scope: str = "exec",
    ) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE sandboxes SET share_token = ?, share_expires_at = ?, share_scope = ? "
            "WHERE id = ?",
            (hash_share_token(token), expires_at, scope if token else None, sandbox_id)
            )
            self._conn.commit()

    def get_by_share_token(self, token: str) -> Optional[dict]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sandboxes WHERE share_token = ?", (hash_share_token(token),)
            ).fetchone()
            if row is None:  # pre-1.6.0 rows stored the token in clear
                row = self._conn.execute(
                    "SELECT * FROM sandboxes WHERE share_token = ?", (token,)
                ).fetchone()
        if not row:
            return None
        rec = dict(row)
        rec["ssh_private_key"] = open_secret(rec.get("ssh_private_key"))
        return rec

    # -- share links (1.7.0) -------------------------------------------------
    #
    # A sandbox can hand out several links at once (one per person, one per
    # ticket) and each is revoked on its own. Only the hash is stored, so the
    # console can never re-print a URL — `token_hint` is the first 8 chars and
    # exists purely so two rows can be told apart.

    def create_share_link(
        self,
        sandbox_id: str,
        token: str,
        scope: str,
        label: Optional[str] = None,
        expires_at: Optional[int] = None,
        created_by: Optional[str] = None,
    ) -> str:
        share_id = secrets.token_hex(4)
        with self._lock:
            self._conn.execute(
                "INSERT INTO shares (id, sandbox_id, token_hash, token_hint, scope, label,"
                " created_at, expires_at, revoked_at, created_by)"
                " VALUES (?,?,?,?,?,?,?,?,NULL,?)",
                (
                    share_id,
                    sandbox_id,
                    hash_share_token(token),
                    token[:8],
                    scope,
                    label,
                    int(time.time()),
                    expires_at,
                    created_by,
                ),
            )
            self._conn.commit()
        return share_id

    def list_share_links(self, sandbox_id: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, sandbox_id, token_hint, scope, label, created_at, expires_at,"
                " revoked_at, created_by FROM shares WHERE sandbox_id = ?"
                " ORDER BY created_at DESC, id DESC",
                (sandbox_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_share_link(self, token: str) -> Optional[dict]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM shares WHERE token_hash = ?", (hash_share_token(token),)
            ).fetchone()
        return dict(row) if row else None

    def revoke_share_link(self, sandbox_id: str, share_id: str) -> bool:
        """True when a row was actually flipped (already-revoked counts as False)."""
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE shares SET revoked_at = ? WHERE id = ? AND sandbox_id = ?"
                " AND revoked_at IS NULL",
                (int(time.time()), share_id, sandbox_id),
            )
            self._conn.commit()
            return cursor.rowcount > 0

    def revoke_all_share_links(self, sandbox_id: str) -> int:
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE shares SET revoked_at = ? WHERE sandbox_id = ? AND revoked_at IS NULL",
                (int(time.time()), sandbox_id),
            )
            self._conn.execute(
                "UPDATE sandboxes SET share_token = NULL, share_expires_at = NULL,"
                " share_scope = NULL WHERE id = ?",
                (sandbox_id,),
            )
            self._conn.commit()
            return cursor.rowcount

    def purge_share_links(self, keep_seconds: int) -> int:
        """Drop dead rows once they are old enough to stop being interesting.

        Revoked and expired links are kept for a while so the console can say
        "this one was revoked 3 minutes ago by ops", but keeping them forever
        turns a small table into a log.
        """
        if keep_seconds <= 0:
            return 0
        now = int(time.time())
        cutoff = now - int(keep_seconds)
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM shares WHERE"
                " (revoked_at IS NOT NULL AND revoked_at < ?)"
                " OR (revoked_at IS NULL AND expires_at IS NOT NULL AND expires_at < ?)",
                (cutoff, cutoff),
            )
            self._conn.commit()
            return cursor.rowcount

    def update_ssh_key(self, sandbox_id: str, public_key: str, private_key: Optional[str] = None) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE sandboxes SET ssh_public_key = ?, ssh_private_key = ? WHERE id = ?",
                (public_key, seal_secret(private_key), sandbox_id),
            )
            self._conn.commit()

    def update_meta(
        self,
        sandbox_id: str,
        name: Optional[str] = None,
        note: Optional[str] = None,
        labels_json: Optional[str] = None,
    ) -> None:
        """Patch the operator-visible fields; None means "leave it as it is"."""
        sets, args = [], []
        if name is not None:
            sets.append("name = ?")
            args.append(name)
        if note is not None:
            sets.append("note = ?")
            args.append(note)
        if labels_json is not None:
            sets.append("labels_json = ?")
            args.append(labels_json)
        if not sets:
            return
        args.append(sandbox_id)
        with self._lock:
            self._conn.execute("UPDATE sandboxes SET " + ", ".join(sets) + " WHERE id = ?", args)
            self._conn.commit()

    # -- reads -------------------------------------------------------------

    def get(self, sandbox_id: str) -> Optional[dict]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sandboxes WHERE id = ?", (sandbox_id,)
            ).fetchone()
        if not row:
            return None
        rec = dict(row)
        rec["ssh_private_key"] = open_secret(rec.get("ssh_private_key"))
        return rec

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

    def count_by_owner(self, owner: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM sandboxes WHERE owner = ?", (owner,)
            ).fetchone()
        return int(row["n"])

    def touch_activity(self, sandbox_id: str, when: int) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE sandboxes SET last_activity = ? WHERE id = ?", (int(when), sandbox_id)
            )
            self._conn.commit()

    def mark_idle_stopped(self, sandbox_id: str, when: Optional[int]) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE sandboxes SET idle_stopped_at = ? WHERE id = ?", (when, sandbox_id)
            )
            self._conn.commit()

    # -- api keys -----------------------------------------------------------

    def insert_key(self, record: dict) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO api_keys (id, label, hash, prefix, scope, created_at, "
                "max_sandboxes, max_ttl, rpm) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record["id"],
                    record["label"],
                    record["hash"],
                    record["prefix"],
                    record["scope"],
                    int(record["created_at"]),
                    record.get("max_sandboxes"),
                    record.get("max_ttl"),
                    record.get("rpm"),
                ),
            )
            self._conn.commit()

    def keys(self, include_revoked: bool = False) -> list[dict]:
        query = "SELECT * FROM api_keys"
        if not include_revoked:
            query += " WHERE revoked_at IS NULL"
        query += " ORDER BY created_at"
        with self._lock:
            rows = self._conn.execute(query).fetchall()
        return [dict(r) for r in rows]

    def key_by_hash(self, key_hash: str) -> Optional[dict]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM api_keys WHERE hash = ? AND revoked_at IS NULL", (key_hash,)
            ).fetchone()
        return dict(row) if row else None

    def key_by_id(self, key_id: str) -> Optional[dict]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM api_keys WHERE id = ?", (key_id,)).fetchone()
        return dict(row) if row else None

    def touch_key(self, key_id: str, when: int) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE api_keys SET last_used_at = ? WHERE id = ?", (int(when), key_id)
            )
            self._conn.commit()

    def revoke_key(self, key_id: str, when: int) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE api_keys SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
                (int(when), key_id),
            )
            self._conn.commit()
        return cur.rowcount > 0

    # -- audit --------------------------------------------------------------

    def backup_to(self, destination: str) -> str:
        """Consistent online copy via `VACUUM INTO` (no need to stop the manager)."""
        with self._lock:
            self._conn.commit()
            try:
                os.unlink(destination)
            except OSError:
                pass
            self._conn.execute("VACUUM INTO ?", (destination,))
        return destination

    def audit(self, row: dict) -> None:
        """Buffer one row; the batch is flushed on size, age, or the next read.

        One commit per API call used to put a synchronous sqlite write on the
        request path. Batching keeps the tail latency flat under load, and every
        audit reader calls flush_audit() first so nothing is ever "missing".
        """
        with self._lock:
            self._audit_buf.append(row)
            first = getattr(self, "_audit_buf_since", 0.0)
            if not first:
                self._audit_buf_since = time.time()
            stale = time.time() - self._audit_buf_since > 0.5
            if len(self._audit_buf) >= 50 or stale:
                self._flush_audit_locked()

    def _read_audit_head(self) -> str:
        """Hash of the newest audit row, so a restart continues the chain."""
        row = self._conn.execute(
            "SELECT hash FROM audit WHERE hash IS NOT NULL ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return row["hash"] if row and row["hash"] else "genesis"

    @staticmethod
    def _audit_hash_v1(prev: str, row: tuple) -> str:
        """The original scheme, kept so rows written before 1.6.6 still verify."""
        payload = "|".join([prev] + ["" if v is None else str(v) for v in row])
        return hashlib.sha256(payload.encode()).hexdigest()

    @staticmethod
    def _audit_hash(prev: str, row: tuple) -> str:
        """Length-prefixed fields, so a boundary cannot be forged.

        v1 joined the fields with "|", which is not injective: actor `a|B` with
        path `C` hashed exactly like actor `a` with path `B|C`. Anyone able to
        edit the table could move a separator, keep the chain intact and still
        change what the row means. Prefixing each field with its own length
        makes the serialisation unambiguous.
        """
        parts = [prev]
        for value in row:
            text = "" if value is None else str(value)
            parts.append(f"{len(text)}:{text}")
        return hashlib.sha256("".join(parts).encode()).hexdigest()

    def _flush_audit_locked(self) -> None:
        buf = getattr(self, "_audit_buf", [])
        if not buf:
            return
        # `core` is exactly what the hash chain covers, and it must stay the same
        # 9 fields forever: the verifier rebuilds the digest from these values,
        # so appending a column here would invalidate every row already written.
        # `key_id` therefore travels beside `core`, not inside it.
        rows = [
            (
                (
                    int(r["ts"]),
                    r.get("actor"),
                    r.get("scope"),
                    r.get("ip"),
                    r.get("req"),
                    r.get("method"),
                    r.get("path"),
                    int(r.get("status") or 0),
                    int(r.get("ms") or 0),
                ),
                r.get("key_id"),
            )
            for r in buf
        ]
        buf.clear()
        self._audit_buf_since = 0.0
        head = getattr(self, "_audit_head", "genesis") or "genesis"
        chained = []
        for core, key_id in rows:
            digest = self._audit_hash(head, core)
            chained.append((*core, key_id, head, digest))
            head = digest
        self._audit_head = head
        self._conn.executemany(
            "INSERT INTO audit (ts, actor, scope, ip, req, method, path, status, ms, key_id, "
            "prev, hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            chained,
        )
        # Keep the table bounded; it is an operations log, not a warehouse.
        self._audit_since_trim = getattr(self, "_audit_since_trim", 0) + len(rows)
        if self._audit_since_trim >= 200:
            self._conn.execute(
                "DELETE FROM audit WHERE id <= (SELECT MAX(id) - ? FROM audit)",
                (config.AUDIT_LIMIT,),
            )
            self._audit_since_trim = 0
        self._conn.commit()
        self._maybe_anchor_locked()

    def flush_audit(self) -> None:
        with self._lock:
            self._flush_audit_locked()

    # -- audit anchor -------------------------------------------------------

    def _maybe_anchor_locked(self) -> None:
        """Stamp the newest (id, hash) to a one-line file, rate limited.

        Called from the flush path, so it runs at most once per audit batch and
        at most once per `AUDIT_ANCHOR_SECONDS`. The write is atomic (tmp +
        replace) because a half-written anchor would look like tampering.
        """
        if not self._anchor_path:
            return
        interval = max(5, int(config.AUDIT_ANCHOR_SECONDS))
        now = time.time()
        if self._anchor_written_at and now - self._anchor_written_at < interval:
            return
        row = self._conn.execute(
            "SELECT id, hash FROM audit WHERE hash IS NOT NULL ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return
        row_id = int(row["id"])
        if self._anchor_last_id is not None and row_id <= self._anchor_last_id:
            return
        self._anchor_written_at = now  # set first: a broken disk must not spin
        line = json.dumps(
            {"v": 1, "ts": int(now), "id": row_id, "hash": row["hash"]},
            separators=(",", ":"),
        )
        tmp = self._anchor_path + ".tmp"
        try:
            directory = os.path.dirname(self._anchor_path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(line + "\n")
            os.replace(tmp, self._anchor_path)
            try:
                os.chmod(self._anchor_path, 0o600)
            except OSError:
                pass
            self._anchor_last_id = row_id
        except OSError:
            self._anchor_errors += 1
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def audit_anchor(self) -> dict:
        """The anchor file as it is on disk, plus whether it is in use at all."""
        if not self._anchor_path:
            return {"enabled": False}
        info: dict = {
            "enabled": True,
            "path": self._anchor_path,
            "interval": max(5, int(config.AUDIT_ANCHOR_SECONDS)),
            "errors": self._anchor_errors,
            "present": False,
        }
        try:
            with open(self._anchor_path, "r", encoding="utf-8") as handle:
                text = handle.read(4096)
        except FileNotFoundError:
            return info
        except OSError as exc:
            info["error"] = type(exc).__name__
            return info
        try:
            first = text.strip().splitlines()[0]
            data = json.loads(first)
            info.update(
                present=True,
                ts=int(data["ts"]),
                id=int(data["id"]),
                hash=str(data["hash"]),
            )
        except (ValueError, KeyError, IndexError, TypeError):
            info["error"] = "unreadable"
        return info

    def _anchor_verdict(self) -> dict:
        """Compare the anchor against the table: the part an edit cannot fake."""
        info = self.audit_anchor()
        if not info.get("enabled"):
            return {"state": "disabled"}
        if not info.get("present"):
            return {"state": "missing", "path": info.get("path", ""),
                    "error": info.get("error", "")}
        anchor_id = int(info["id"])
        with self._lock:
            row = self._conn.execute(
                "SELECT hash FROM audit WHERE id = ?", (anchor_id,)
            ).fetchone()
            newest = self._conn.execute("SELECT MAX(id) AS m FROM audit").fetchone()
        verdict = {
            "state": "match",
            "id": anchor_id,
            "ts": info["ts"],
            "path": info["path"],
        }
        if row is None:
            newest_id = int((newest["m"] if newest else 0) or 0)
            # Retention dropped the anchored row (normal on a long-lived box), or
            # the database is older than the anchor (restored an old backup).
            verdict["state"] = "behind" if anchor_id > newest_id else "trimmed"
            verdict["newest"] = newest_id
            return verdict
        if (row["hash"] or "") != info["hash"]:
            verdict["state"] = "mismatch"
        return verdict

    def audit_anchor_state(self) -> dict:
        """The anchor file plus the cheap verdict, for the console.

        One small file read and two indexed lookups: opening the audit panel must
        not walk every retained row (that is `_audit_verify_chain()`, reachable
        only through the explicit verify). Keys are the file's own (`enabled`,
        `path`, `interval`, `errors`, `present`, `ts`, `id`, `hash`) plus `state`
        and, when the anchored row is gone, `newest`, plus `age` / `stale` so the
        console can tell "matches" apart from "nobody has refreshed this for hours".
        """
        out = self.audit_anchor()
        verdict = self._anchor_verdict()
        for key, value in verdict.items():
            if key != "state":
                out.setdefault(key, value)
        out["state"] = verdict.get("state", "disabled")
        if out.get("present") and out.get("ts"):
            # "Still matches" is not the same promise as "still being written".
            # An anchor nothing has refreshed for hours proves only that the head
            # existed back then, so the console needs to see how old it is; the
            # threshold is twice the write interval with a minute of floor, which
            # tolerates one skipped write without crying wolf.
            try:
                age = max(0, int(time.time()) - int(out["ts"]))
            except (TypeError, ValueError):
                age = None
            if age is not None:
                out["age"] = age
                out["stale"] = age > max(60, 2 * int(out.get("interval") or 30))
        return out

    def audit_verify(self, limit: Optional[int] = None) -> dict:
        """Recompute the chain, then check the newest link against the anchor."""
        result = self._audit_verify_chain(limit)
        result["anchor"] = self._anchor_verdict()
        return result

    def _audit_verify_chain(self, limit: Optional[int] = None) -> dict:
        """Recompute the hash chain over the retained rows.

        Rows dropped by retention trimming are gone, so the oldest surviving row
        is treated as the start of the window; every link after it must match.
        A break means the database was edited outside the manager.
        """
        self.flush_audit()
        with self._lock:
            # `limit` means "check the newest N rows": the tail is what matters
            # after a suspected intrusion, and the oldest rows are the ones the
            # retention trim drops first.
            sql = "SELECT * FROM audit ORDER BY id ASC"
            args: list = []
            if limit:
                sql = (
                    "SELECT * FROM (SELECT * FROM audit ORDER BY id DESC LIMIT ?) "
                    "ORDER BY id ASC"
                )
                args.append(int(limit))
            rows = [dict(r) for r in self._conn.execute(sql, args)]
        checked = 0
        legacy = 0
        v1_rows = 0
        prev_hash = None
        started = False
        for row in rows:
            values = (
                int(row["ts"]), row.get("actor"), row.get("scope"), row.get("ip"),
                row.get("req"), row.get("method"), row.get("path"),
                int(row.get("status") or 0), int(row.get("ms") or 0),
            )
            expected = row.get("hash")
            if not expected and not started:
                # Rows written before the chain existed cannot be verified; the
                # legacy prefix is reported and skipped.
                legacy += 1
                continue
            if not expected:
                return {"ok": False, "checked": checked, "rows": len(rows),
                        "broken_id": row["id"], "reason": "missing hash"}
            started = True

            if prev_hash is not None and row.get("prev") != prev_hash:
                return {"ok": False, "checked": checked, "rows": len(rows),
                        "broken_id": row["id"], "reason": "prev hash mismatch"}
            prev = row.get("prev") or "genesis"
            if self._audit_hash(prev, values) == expected:
                pass
            elif self._audit_hash_v1(prev, values) == expected:
                v1_rows += 1
            else:
                return {"ok": False, "checked": checked, "rows": len(rows),
                        "broken_id": row["id"], "reason": "row hash mismatch"}
            prev_hash = expected
            checked += 1
        return {"ok": True, "checked": checked, "rows": len(rows), "legacy": legacy,
                "legacy_hash_rows": v1_rows,
                "window": [rows[0]["id"], rows[-1]["id"]] if rows else [],
                "head": getattr(self, "_audit_head", "")}

    def _audit_filter(self, actor: Optional[str] = None, req: Optional[str] = None,
                      since: Optional[int] = None, until: Optional[int] = None,
                      status: Optional[str] = None, method: Optional[str] = None,
                      key: Optional[str] = None
                      ) -> tuple[str, list]:
        """The WHERE clause every audit reader shares.

        1.9.35: the console can walk past the newest page, so "how many rows
        match this filter" became a second question over the same conditions.
        1.9.43: there were three copies by then -- `audit_range` and `audit_iter`
        hand-rolled their own, and neither knew about `req`, so filtering the
        panel by request id and pressing 导出 CSV exported everything. Every
        reader goes through here now, and a new condition cannot reach one of
        them and miss the others.
        """
        query = ""
        args: list = []
        if actor:
            query += " AND actor = ?"
            args.append(actor)
        if req:
            # Joins the row to the X-Request-Id the console shows in an error
            # toast, so one failing click becomes one query.
            query += " AND req = ?"
            args.append(req)
        if since is not None:
            query += " AND ts >= ?"
            args.append(int(since))
        if until is not None:
            query += " AND ts <= ?"
            args.append(int(until))
        if status:
            low, high = status_bounds(status)
            query += " AND status BETWEEN ? AND ?"
            args.extend((low, high))
        if method:
            # Stored upper-cased by the middleware; accept either case here.
            query += " AND method = ?"
            args.append(str(method).strip().upper())
        if key:
            # 1.9.50: a label is not an identity. Two keys may both be called
            # `ci-bot` (one revoked, one issued last week), and `actor = ?`
            # then answers for both of them at once. `key_id` is the row in
            # `api_keys` -- it survives a rename and never collides, which is
            # why `/api/usage` already groups by it.
            query += " AND key_id = ?"
            args.append(str(key).strip())
        return query, args

    def sandbox_names(self) -> dict:
        """Every box the database still knows, keyed by a dash-insensitive id.

        Only asked once per audit page (see `_label_audit_sandboxes`), and the
        table is small -- a quota-bounded list of live boxes -- so reading all of
        it is cheaper than teaching SQL to normalise uuids. Keys drop dashes and
        case so `2f4e5e0f-8b21-...` and `2f4e5e0f8b21...` land on one entry,
        exactly like `sidKey()` does in the console.
        """
        with self._lock:
            rows = list(self._conn.execute("SELECT id, name FROM sandboxes"))
        out = {}
        for sid, name in rows:
            out[re.sub(r"[^0-9a-zA-Z]", "", str(sid)).lower()] = {"id": sid, "name": name}
        return out

    def audit_tail(self, limit: int = 200, actor: Optional[str] = None,
                   req: Optional[str] = None, since: Optional[int] = None,
                   until: Optional[int] = None, status: Optional[str] = None,
                   offset: int = 0, method: Optional[str] = None,
                   key: Optional[str] = None) -> list[dict]:
        """Newest first; `offset` walks older through the same filter."""
        if offset < 0:
            raise ValueError("offset must be >= 0")
        self.flush_audit()
        where, args = self._audit_filter(actor, req, since=since, until=until, status=status,
                                         method=method, key=key)
        query = "SELECT * FROM audit WHERE 1=1" + where + " ORDER BY id DESC LIMIT ? OFFSET ?"
        args.append(int(limit))
        args.append(int(offset))
        with self._lock:
            rows = self._conn.execute(query, args).fetchall()
        return [dict(r) for r in rows]

    def audit_count(self, actor: Optional[str] = None, req: Optional[str] = None,
                    since: Optional[int] = None, until: Optional[int] = None,
                    status: Optional[str] = None, method: Optional[str] = None,
                    key: Optional[str] = None) -> int:
        """Rows the filter matches, for the pager's "第 x / y 页".

        Same WHERE clause as `audit_tail`, and cheap for the same reason the
        panel exists at all: the audit table is capped by `AUDIT_LIMIT`.
        """
        self.flush_audit()
        where, args = self._audit_filter(actor, req, since=since, until=until, status=status,
                                         method=method, key=key)
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM audit WHERE 1=1" + where, args).fetchone()
        return int(row["n"]) if row is not None else 0

    def usage_by_key(self, since: Optional[int] = None,
                     until: Optional[int] = None,
                     key: Optional[str] = None,
                     actor: Optional[str] = None) -> dict:
        """Calls, errors and latency per key over the retained audit window.

        Attribution is `key_id` (the uuid in `api_keys`), which survives a
        rename and never collides when two keys share a label. Rows written
        before 1.6.8, the bootstrap principal and OIDC sessions have no key row,
        so they are attributed by actor label and reported with `source`
        `"actor"` — the console shows them under their label instead of hiding
        them, because "no key" traffic is exactly what an operator wants to see.

        Everything is one GROUP BY per question: the audit table is capped by
        `AUDIT_LIMIT`, so this stays a small scan even on a busy box.

        1.9.70: the window was the only thing this question could be narrowed by,
        so "how much has *this* key been calling" -- the exact question the key
        panel sends you here to answer -- could only be read by eye off a table of
        every key. `key` and `actor` are the same two conditions the trail already
        takes (and the same pair 1.9.50 made distinguishable), applied to both
        GROUP BYs so the bars and the table never disagree about the filter.
        """
        self.flush_audit()
        where = ""
        args: list = []
        if since is not None:
            where += " AND ts >= ?"
            args.append(int(since))
        if until is not None:
            where += " AND ts <= ?"
            args.append(int(until))
        # A pinned key answers for the label already (1.9.50), so the two are
        # exclusive here exactly as they are in `_audit_filter`.
        # The item building below reuses the name `key` for the key row it found,
        # so the question itself is remembered here, before that loop runs.
        want_key = str(key) if key else None
        want_actor = None if want_key else (str(actor) if actor else None)
        if want_key:
            where += " AND COALESCE(key_id, '') = ?"
            args.append(want_key)
        elif want_actor:
            where += " AND actor = ?"
            args.append(want_actor)
        with self._lock:
            groups = self._conn.execute(
                "SELECT COALESCE(key_id, '') AS key_id, actor, COUNT(*) AS calls, "
                "SUM(CASE WHEN status >= 400 THEN 1 ELSE 0 END) AS errors, "
                "AVG(ms) AS avg_ms, MAX(ms) AS max_ms, MAX(ts) AS last_ts "
                "FROM audit WHERE 1=1" + where +
                " GROUP BY key_id, actor ORDER BY calls DESC, actor ASC",
                tuple(args),
            ).fetchall()
            known = {
                row["id"]: dict(row)
                for row in self._conn.execute(
                    "SELECT id, label, prefix, scope, revoked_at FROM api_keys"
                ).fetchall()
            }
            days = self._conn.execute(
                "SELECT (ts / 86400) * 86400 AS day, COUNT(*) AS calls, "
                "SUM(CASE WHEN status >= 400 THEN 1 ELSE 0 END) AS errors "
                "FROM audit WHERE 1=1" + where +
                " GROUP BY day ORDER BY day ASC",
                tuple(args),
            ).fetchall()
        items: list[dict] = []
        for row in groups:
            key_id = row["key_id"]
            key = known.get(key_id) if key_id else None
            items.append({
                "key_id": key_id or None,
                "label": (key or {}).get("label") or row["actor"] or "anonymous",
                "prefix": (key or {}).get("prefix") or "",
                "scope": (key or {}).get("scope") or "",
                "revoked": bool((key or {}).get("revoked_at")),
                "source": "key" if key else "actor",
                "calls": row["calls"],
                "errors": row["errors"] or 0,
                "avg_ms": round(float(row["avg_ms"] or 0.0), 1),
                "max_ms": int(row["max_ms"] or 0),
                "last_ts": int(row["last_ts"] or 0),
            })
        return {
            "items": items,
            "days": [{"ts": int(r["day"]), "calls": r["calls"],
                      "errors": r["errors"] or 0} for r in days],
            "totals": {
                "calls": sum(item["calls"] for item in items),
                "errors": sum(item["errors"] for item in items),
                "keys": sum(1 for item in items if item["source"] == "key"),
                "actors": sum(1 for item in items if item["source"] == "actor"),
            },
            "since": int(since) if since is not None else None,
            "until": int(until) if until is not None else None,
            # 1.9.70: say which question was answered, so a caller that sent both
            # a key and a label can see the key won instead of guessing.
            "filters": {"key": want_key, "actor": want_actor},
        }

    def audit_range(
        self,
        since: Optional[int] = None,
        until: Optional[int] = None,
        actor: Optional[str] = None,
        limit: int = 50000,
        req: Optional[str] = None,
        status: Optional[str] = None,
        method: Optional[str] = None,
        key: Optional[str] = None,
    ) -> list[dict]:
        """Ascending slice of the audit table, for the JSON export."""
        self.flush_audit()
        where, args = self._audit_filter(actor, req, since=since, until=until, status=status,
                                         method=method, key=key)
        query = "SELECT * FROM audit WHERE 1=1" + where + " ORDER BY id LIMIT ?"
        args.append(int(limit))
        return list(self._walk(query, tuple(args)))

    # -- snapshots ----------------------------------------------------------

    def add_snapshot(self, row: dict) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO snapshots (id, sandbox_id, label, created_at, size_bytes, path, remote, sha256) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    row["id"],
                    row["sandbox_id"],
                    row.get("label"),
                    int(row["created_at"]),
                    int(row["size_bytes"]),
                    row["path"],
                    row.get("remote"),
                    row.get("sha256"),
                ),
            )
            self._conn.commit()

    def snapshots(self, sandbox_id: Optional[str] = None) -> list[dict]:
        query = "SELECT * FROM snapshots"
        args: tuple = ()
        if sandbox_id:
            query += " WHERE sandbox_id = ?"
            args = (sandbox_id,)
        query += " ORDER BY created_at"
        with self._lock:
            rows = self._conn.execute(query, args).fetchall()
        return [dict(r) for r in rows]

    def snapshot_stats(self) -> dict:
        """One aggregate row instead of walking every snapshot on each scrape."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS count, COALESCE(SUM(size_bytes), 0) AS bytes, "
                "COALESCE(SUM(CASE WHEN sha256 IS NULL THEN 1 ELSE 0 END), 0) AS unsigned "
                "FROM snapshots"
            ).fetchone()
        return {"count": int(row["count"]), "bytes": int(row["bytes"]), "unsigned": int(row["unsigned"])}

    def get_snapshot(self, snap_id: str) -> Optional[dict]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM snapshots WHERE id = ?", (snap_id,)).fetchone()
        return dict(row) if row else None

    def snapshots_before(self, cutoff: int) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM snapshots WHERE created_at < ? ORDER BY created_at", (int(cutoff),)
            ).fetchall()
        return [dict(r) for r in rows]

    def set_snapshot_digest(self, snap_id: str, digest: str) -> bool:
        """Backfill a digest, but never overwrite one that is already there.

        The WHERE clause is the safety: a row that gained a digest while the hash
        was being computed (a re-snapshot under the same id is impossible, but a
        concurrent backfill is not) keeps the first answer. Returning False lets
        the caller report "already sealed" instead of guessing.
        """
        with self._lock:
            cur = self._conn.execute(
                "UPDATE snapshots SET sha256 = ? WHERE id = ? AND (sha256 IS NULL OR sha256 = '')",
                (digest, snap_id),
            )
            self._conn.commit()
            return cur.rowcount > 0

    # 1.12.0 追回：这一版插 set_snapshot_note 时把整段吞掉过一次，
    # snapshot_delete 直接 AttributeError 500——e2e 才发现，本地单测照不到。
    def drop_snapshot(self, snap_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM snapshots WHERE id = ?", (snap_id,))
            self._conn.commit()

    def set_snapshot_note(
        self, snap_id: str, note: Optional[str], label: Optional[str] = None
    ) -> bool:
        """Rewrite a snapshot's note (and optionally its label); False when the row is gone.

        Only these two columns are writable: size, digest and path are facts about
        the archive on disk, and letting a caller edit them would turn a label box
        into a way to make a broken snapshot look intact.
        """
        sets = ["note = ?"]
        args: list = [note]
        if label is not None:
            sets.append("label = ?")
            args.append(label)
        args.append(snap_id)
        with self._lock:
            cur = self._conn.execute(
                "UPDATE snapshots SET " + ", ".join(sets) + " WHERE id = ?", tuple(args)
            )
            self._conn.commit()
            return cur.rowcount > 0

    def export_table(self, table: str, limit: int = 20000) -> tuple[list[str], list[list]]:
        """One table as (columns, rows) for the旁路导出 route.

        The whitelist is the point: the route takes a table name from the URL, so
        anything not listed here never reaches SQL. Secret-looking columns are
        dropped by name -- an export is a file people mail around, and a hashed
        API key in it is still worth something to whoever reads it.
        """
        if table not in EXPORT_TABLES:
            raise KeyError(table)
        with self._lock:
            cur = self._conn.execute("SELECT * FROM " + table + " LIMIT ?", (int(limit),))
            columns = [d[0] for d in cur.description or ()]
            rows = [list(r) for r in cur.fetchall()]
        keep = [
            i for i, name in enumerate(columns)
            if not any(bad in name.lower() for bad in ("hash", "secret", "token"))
        ]
        columns = [columns[i] for i in keep]
        rows = [[row[i] for i in keep] for row in rows]
        return columns, rows

    def __iter__(self) -> Iterator[dict]:
        return iter(self.list())
