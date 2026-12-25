"""SQLite persistence for app state: knowledge bases, config versions, jobs, indexed documents, traces, cache,
people, sessions and the audit log.

One connection per ``Database`` guarded by a lock; WAL mode lets API processes and the worker share the file, and
conversation memory and rate limits live here too, so several API processes behind one proxy agree.
Several machines share PostgreSQL instead (``postgres.PostgresDatabase``), so queries keep to the SQL both know.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ragkit import __version__
from ragkit.config import INDEX_STAGES, KnowledgeBaseConfig
from ragkit.settings import Settings

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS knowledge_bases (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    created_at REAL NOT NULL,
    active_version INTEGER NOT NULL,
    built_version INTEGER,
    built_index_hash TEXT,
    active_collection TEXT
);
CREATE TABLE IF NOT EXISTS config_versions (
    kb_id TEXT NOT NULL REFERENCES knowledge_bases(id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    config TEXT NOT NULL,
    index_hash TEXT NOT NULL,
    query_hash TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (kb_id, version)
);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    kb_id TEXT NOT NULL REFERENCES knowledge_bases(id) ON DELETE CASCADE,
    config_version INTEGER NOT NULL,
    status TEXT NOT NULL,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL,
    heartbeat_at REAL,
    error TEXT,
    summary TEXT
);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status, created_at);
CREATE TABLE IF NOT EXISTS job_stages (
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    stage TEXT NOT NULL,
    position INTEGER NOT NULL,
    status TEXT NOT NULL,
    items_in INTEGER NOT NULL DEFAULT 0,
    items_out INTEGER NOT NULL DEFAULT 0,
    items_skipped INTEGER NOT NULL DEFAULT 0,
    items_failed INTEGER NOT NULL DEFAULT 0,
    started_at REAL,
    finished_at REAL,
    detail TEXT,
    PRIMARY KEY (job_id, stage)
);
CREATE TABLE IF NOT EXISTS job_failures (
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    document TEXT NOT NULL,
    stage TEXT NOT NULL,
    error TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS indexed_documents (
    collection TEXT NOT NULL,
    uri TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    chunk_count INTEGER NOT NULL,
    indexed_at REAL NOT NULL,
    report TEXT,
    PRIMARY KEY (collection, uri)
);
CREATE TABLE IF NOT EXISTS enrichment_cache (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    created_at REAL NOT NULL,
    kb_id TEXT
);
CREATE TABLE IF NOT EXISTS chunk_edits (
    kb_id TEXT NOT NULL REFERENCES knowledge_bases(id) ON DELETE CASCADE,
    uri TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    text TEXT,
    excluded INTEGER NOT NULL DEFAULT 0,
    original TEXT NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (kb_id, uri, ordinal)
);
CREATE TABLE IF NOT EXISTS traces (
    id TEXT PRIMARY KEY,
    kb_id TEXT NOT NULL REFERENCES knowledge_bases(id) ON DELETE CASCADE,
    config_version INTEGER NOT NULL,
    session_id TEXT,
    created_at REAL NOT NULL,
    outcome TEXT NOT NULL,
    total_ms REAL NOT NULL,
    ttft_ms REAL,
    cache_hit INTEGER NOT NULL,
    confidence REAL,
    retries INTEGER NOT NULL,
    verify TEXT,
    query TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS traces_kb_time ON traces(kb_id, created_at DESC);
CREATE TABLE IF NOT EXISTS access_rules (  -- folders only some people may see (access.py)
    kb_id TEXT NOT NULL REFERENCES knowledge_bases(id) ON DELETE CASCADE,
    folder TEXT NOT NULL,
    people TEXT NOT NULL,  -- JSON: user ids
    PRIMARY KEY (kb_id, folder)
);
CREATE TABLE IF NOT EXISTS golden_sets (
    kb_id TEXT PRIMARY KEY REFERENCES knowledge_bases(id) ON DELETE CASCADE,
    items TEXT NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS eval_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kb_id TEXT NOT NULL REFERENCES knowledge_bases(id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    ran_at REAL NOT NULL,
    reason TEXT NOT NULL,
    report TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS eval_runs_kb ON eval_runs(kb_id, id DESC);
CREATE TABLE IF NOT EXISTS answer_cache (
    scope TEXT NOT NULL,
    question_key TEXT NOT NULL,
    question TEXT NOT NULL,
    embedding TEXT,
    answer TEXT NOT NULL,
    citations TEXT NOT NULL,
    asks INTEGER NOT NULL,
    last_asked_at REAL NOT NULL,
    PRIMARY KEY (scope, question_key)
);
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    email TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL,
    password_hash TEXT,
    invite_hash TEXT UNIQUE,
    invite_expires REAL,
    disabled INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires_at REAL NOT NULL
);
-- Scoped API keys (H2): only a hash is kept; the key is shown once when it is made.
-- Sign-in services (Google, Microsoft, Okta...) and who each of their people is here.
CREATE TABLE IF NOT EXISTS sign_in_services (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    issuer TEXT NOT NULL UNIQUE,
    client_id TEXT NOT NULL,
    secret TEXT NOT NULL,  -- encrypted (connections.encrypt)
    app_url TEXT NOT NULL,
    domains TEXT NOT NULL,  -- JSON: people from these join without an invitation
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS sign_in_identities (
    service_id TEXT NOT NULL REFERENCES sign_in_services(id) ON DELETE CASCADE,
    subject TEXT NOT NULL,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    PRIMARY KEY (service_id, subject),
    UNIQUE (service_id, user_id)
);
CREATE TABLE IF NOT EXISTS api_keys (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    prefix TEXT NOT NULL,
    kb_id TEXT REFERENCES knowledge_bases(id) ON DELETE CASCADE,  -- NULL: every chatbot
    scope TEXT NOT NULL,  -- ask | manage
    created_by TEXT NOT NULL,
    created_at REAL NOT NULL,
    last_used_at REAL
);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    target TEXT,
    status INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS model_prices (
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    input REAL NOT NULL,  -- US dollars per million tokens
    output REAL NOT NULL,
    PRIMARY KEY (provider, model)
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS model_connections (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    name TEXT NOT NULL UNIQUE,
    base_url TEXT NOT NULL,
    api_key TEXT,  -- encrypted (connections.encrypt)
    key_hint TEXT,
    created_at REAL NOT NULL
);
-- Accounts for connectors (S3, databases, Atlassian, Microsoft 365, Google Drive, Notion).
CREATE TABLE IF NOT EXISTS source_accounts (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    name TEXT NOT NULL UNIQUE,
    settings TEXT NOT NULL,  -- JSON, not secret
    secret TEXT NOT NULL,  -- JSON, encrypted (connections.encrypt)
    hint TEXT,
    created_at REAL NOT NULL
);
-- Shared by every API process: conversation memory and rate-limit hits.
CREATE TABLE IF NOT EXISTS conversation_turns (
    session_key TEXT NOT NULL,
    at REAL NOT NULL,
    question TEXT NOT NULL,
    answer TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS turns_session ON conversation_turns(session_key, at);
CREATE TABLE IF NOT EXISTS rate_hits (
    key TEXT NOT NULL,
    at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS rate_key ON rate_hits(key, at);
"""

# Columns introduced after a table was: CREATE TABLE IF NOT EXISTS leaves existing tables as they are.
ADDED_COLUMNS = (
    ("indexed_documents", "report", "TEXT"),
    ("knowledge_bases", "share_token", "TEXT"),
    ("enrichment_cache", "kb_id", "TEXT"),
    ("traces", "feedback", "INTEGER"),  # 1 helpful, -1 not, NULL unrated
    ("traces", "cost", "REAL"),  # US dollars, NULL when unpriced
)

USER_FIELDS = (
    "id, email, name, role, disabled, created_at, invite_expires, (password_hash IS NOT NULL OR EXISTS "
    "(SELECT 1 FROM sign_in_identities i WHERE i.user_id = users.id)) AS joined"
)

TERMINAL_JOB_STATES = ("completed", "completed_with_errors", "failed", "cancelled")
MEMORY_TTL_S = 12 * 3600  # a conversation forgets turns older than this
MEMORY_TURNS_KEPT = 50
RATE_WINDOW_MAX_S = 86400  # the longest rate-limit window (the daily share cap)


class Database:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._back_up_before_upgrade(path)
            self._conn.executescript(SCHEMA)
            self._migrate()
            self._conn.execute("INSERT OR REPLACE INTO meta VALUES ('version', ?)", (__version__,))

    def _back_up_before_upgrade(self, path: Path) -> None:
        """Copy the database aside before a different version changes it, so the old version can be put back."""
        tables = {row["name"] for row in self._conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if "knowledge_bases" not in tables:
            return  # a new install
        row = (
            self._conn.execute("SELECT value FROM meta WHERE key = 'version'").fetchone() if "meta" in tables else None
        )
        previous = row["value"] if row else "0.1.0"  # the last version that didn't record itself
        if previous == __version__:
            return
        folder = path.parent / "before-upgrade"
        folder.mkdir(exist_ok=True)
        target = folder / f"{path.stem}-{previous}-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:4]}.db"
        copy = sqlite3.connect(target)
        try:
            self._conn.backup(copy)
        finally:
            copy.close()
        logger.info("upgrading from %s to %s; the previous database is kept at %s", previous, __version__, target)
        for old in sorted(folder.glob("*.db"), key=lambda file: file.stat().st_mtime)[:-3]:
            old.unlink(missing_ok=True)

    def _migrate(self) -> None:
        for table, column, kind in ADDED_COLUMNS:
            if column not in {row["name"] for row in self._conn.execute(f"PRAGMA table_info({table})")}:
                self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
        self._conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS kb_share ON knowledge_bases(share_token)")

    def close(self) -> None:
        self._conn.close()

    def save_copy(self, target: Path) -> None:
        """A consistent copy, made while others keep reading and writing (SQLite's online backup)."""
        copy = sqlite3.connect(target)
        try:
            with self._lock:
                self._conn.backup(copy)
        finally:
            copy.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")

    def _all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(row) for row in self._conn.execute(sql, params).fetchall()]

    def _one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        rows = self._all(sql, params)
        return rows[0] if rows else None

    def _run(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        with self._lock:
            return self._conn.execute(sql, params).rowcount

    # Knowledge bases and config versions

    def create_kb(self, name: str, config: KnowledgeBaseConfig) -> str:
        kb_id = "kb_" + uuid.uuid4().hex[:12]
        now = time.time()
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO knowledge_bases (id, name, created_at, active_version) VALUES (?, ?, ?, 1)",
                (kb_id, name, now),
            )
            self._insert_version(conn, kb_id, 1, config, now)
        return kb_id

    def list_kbs(self, kb_id: str | None = None) -> list[dict[str, Any]]:
        return self._all(
            """SELECT kb.*, cv.index_hash AS active_index_hash,
                      (SELECT COUNT(*) FROM indexed_documents d WHERE d.collection = kb.active_collection)
                          AS document_count,
                      (SELECT COALESCE(SUM(chunk_count), 0) FROM indexed_documents d
                          WHERE d.collection = kb.active_collection) AS chunk_count
               FROM knowledge_bases kb
               JOIN config_versions cv ON cv.kb_id = kb.id AND cv.version = kb.active_version
               WHERE ? IS NULL OR kb.id = ?
               ORDER BY kb.created_at""",
            (kb_id, kb_id),
        )

    def get_kb(self, kb_id: str) -> dict[str, Any] | None:
        return next(iter(self.list_kbs(kb_id)), None)

    def get_kb_by_share(self, token: str) -> dict[str, Any] | None:
        row = self._one("SELECT id FROM knowledge_bases WHERE share_token = ?", (token,))
        return self.get_kb(row["id"]) if row else None

    def set_share_token(self, kb_id: str, token: str | None) -> None:
        self._run("UPDATE knowledge_bases SET share_token = ? WHERE id = ?", (token, kb_id))

    def get_kb_by_name(self, name: str) -> dict[str, Any] | None:
        return next((kb for kb in self.list_kbs() if kb["name"] == name), None)

    def delete_kb(self, kb_id: str) -> None:
        with self.transaction() as conn:
            conn.execute("DELETE FROM knowledge_bases WHERE id = ?", (kb_id,))
            self._erase_answers(conn, kb_id)  # cached answers quote the documents, so they go with the chatbot
            conn.execute("DELETE FROM enrichment_cache WHERE kb_id = ?", (kb_id,))  # written from its documents

    def add_config_version(self, kb_id: str, config: KnowledgeBaseConfig) -> int:
        with self.transaction() as conn:
            row = conn.execute("SELECT MAX(version) AS n FROM config_versions WHERE kb_id = ?", (kb_id,)).fetchone()
            version = int(row["n"] or 0) + 1
            self._insert_version(conn, kb_id, version, config, time.time())
            conn.execute("UPDATE knowledge_bases SET active_version = ? WHERE id = ?", (version, kb_id))
        return version

    @staticmethod
    def _insert_version(
        conn: sqlite3.Connection, kb_id: str, version: int, config: KnowledgeBaseConfig, now: float
    ) -> None:
        conn.execute(
            "INSERT INTO config_versions VALUES (?, ?, ?, ?, ?, ?)",
            (kb_id, version, config.model_dump_json(), config.index_fingerprint(), config.query_fingerprint(), now),
        )

    def get_config(self, kb_id: str, version: int | None = None) -> tuple[int, KnowledgeBaseConfig]:
        if version is None:
            kb = self._one("SELECT active_version FROM knowledge_bases WHERE id = ?", (kb_id,))
            if kb is None:
                raise KeyError(kb_id)
            version = int(kb["active_version"])
        row = self._one("SELECT config FROM config_versions WHERE kb_id = ? AND version = ?", (kb_id, version))
        if row is None:
            raise KeyError(f"{kb_id} v{version}")
        return version, KnowledgeBaseConfig.model_validate_json(row["config"])

    def serving_config(self, kb_id: str, version: int | None = None) -> tuple[int, KnowledgeBaseConfig]:
        """A version's settings for answering now: whatever shaped the index stays as it was built.

        Settings can change before the rebuild that applies them. A question embedded with a new search model would
        not fit vectors made by the old one.
        """
        version, config = self.get_config(kb_id, version)
        kb = self.get_kb(kb_id)
        if kb is None or kb["built_version"] is None or config.index_fingerprint() == kb["built_index_hash"]:
            return version, config
        _, built = self.get_config(kb_id, kb["built_version"])
        return version, config.model_copy(update={stage: getattr(built, stage) for stage in INDEX_STAGES})

    def list_versions(self, kb_id: str) -> list[dict[str, Any]]:
        return self._all(
            "SELECT version, index_hash, query_hash, created_at FROM config_versions WHERE kb_id = ? "
            "ORDER BY version DESC",
            (kb_id,),
        )

    def activate_index(self, kb_id: str, version: int, index_hash: str, collection: str) -> str | None:
        """Point the KB at a freshly built collection; returns the previous collection, if any."""
        with self.transaction() as conn:
            row = conn.execute("SELECT active_collection FROM knowledge_bases WHERE id = ?", (kb_id,)).fetchone()
            conn.execute(
                "UPDATE knowledge_bases SET built_version = ?, built_index_hash = ?, active_collection = ? "
                "WHERE id = ?",
                (version, index_hash, collection, kb_id),
            )
        previous = row["active_collection"] if row else None
        return previous if previous != collection else None

    def clear_index(self, kb_id: str) -> None:
        """Forget a chatbot's index (after a restore onto a vector store that lacks it)."""
        self._run(
            "UPDATE knowledge_bases SET built_version = NULL, built_index_hash = NULL, active_collection = NULL "
            "WHERE id = ?",
            (kb_id,),
        )

    # Jobs

    def create_job(self, kb_id: str, config_version: int, stages: list[str]) -> str:
        job_id = "job_" + uuid.uuid4().hex[:12]
        with self.transaction() as conn:
            busy = conn.execute(
                "SELECT id FROM jobs WHERE kb_id = ? AND status IN ('queued', 'running')", (kb_id,)
            ).fetchone()
            if busy:
                raise JobConflictError(busy["id"])
            conn.execute(
                "INSERT INTO jobs (id, kb_id, config_version, status, created_at) VALUES (?, ?, ?, 'queued', ?)",
                (job_id, kb_id, config_version, time.time()),
            )
            conn.executemany(
                "INSERT INTO job_stages (job_id, stage, position, status) VALUES (?, ?, ?, 'pending')",
                [(job_id, name, position) for position, name in enumerate(stages)],
            )
        return job_id

    def claim_job(self, stale_after_s: float = 60.0) -> dict[str, Any] | None:
        """Atomically take the oldest queued job, or resume one whose worker stopped heartbeating."""
        now = time.time()
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM jobs WHERE status = 'queued' OR (status = 'running' AND heartbeat_at < ?) "
                "ORDER BY created_at LIMIT 1",
                (now - stale_after_s,),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE jobs SET status = 'running', started_at = COALESCE(started_at, ?), heartbeat_at = ? "
                "WHERE id = ?",
                (now, now, row["id"]),
            )
        return dict(row) | {"status": "running"}

    def heartbeat(self, job_id: str) -> bool:
        """Refresh the job heartbeat; returns True when cancellation was requested."""
        self._run("UPDATE jobs SET heartbeat_at = ? WHERE id = ?", (time.time(), job_id))
        row = self._one("SELECT cancel_requested FROM jobs WHERE id = ?", (job_id,))
        return bool(row and row["cancel_requested"])

    def request_cancel(self, job_id: str) -> bool:
        changed = self._run(
            "UPDATE jobs SET cancel_requested = 1 WHERE id = ? AND status IN ('queued', 'running')", (job_id,)
        )
        self._run(
            "UPDATE jobs SET status = 'cancelled', finished_at = ? WHERE id = ? AND status = 'queued'",
            (time.time(), job_id),
        )
        return changed > 0

    def finish_job(self, job_id: str, status: str, error: str | None, summary: dict[str, Any]) -> None:
        self._run(
            "UPDATE jobs SET status = ?, error = ?, summary = ?, finished_at = ? WHERE id = ?",
            (status, error, json.dumps(summary), time.time(), job_id),
        )

    def update_stage(self, job_id: str, stage_name: str, **fields: Any) -> None:
        allowed = {
            "status",
            "items_in",
            "items_out",
            "items_skipped",
            "items_failed",
            "started_at",
            "finished_at",
            "detail",
        }
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"unknown stage fields {unknown}")
        if "detail" in fields and not isinstance(fields["detail"], str):
            fields["detail"] = json.dumps(fields["detail"])
        assignments = ", ".join(f"{key} = ?" for key in fields)
        self._run(
            f"UPDATE job_stages SET {assignments} WHERE job_id = ? AND stage = ?",  # noqa: S608 - keys allowlisted
            (*fields.values(), job_id, stage_name),
        )

    def add_failure(self, job_id: str, document: str, stage_name: str, error: str) -> None:
        self._run("INSERT INTO job_failures VALUES (?, ?, ?, ?)", (job_id, document, stage_name, error[:2000]))

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        job = self._one("SELECT * FROM jobs WHERE id = ?", (job_id,))
        if job is None:
            return None
        job["summary"] = json.loads(job["summary"]) if job["summary"] else None
        job["stages"] = self._all("SELECT * FROM job_stages WHERE job_id = ? ORDER BY position", (job_id,))
        for row in job["stages"]:
            row["detail"] = json.loads(row["detail"]) if row["detail"] else None
        job["failures"] = self._all("SELECT document, stage, error FROM job_failures WHERE job_id = ?", (job_id,))
        return job

    def list_jobs(self, kb_id: str, limit: int = 20) -> list[dict[str, Any]]:
        return self._all(
            "SELECT id, config_version, status, created_at, started_at, finished_at, error FROM jobs "
            "WHERE kb_id = ? ORDER BY created_at DESC LIMIT ?",
            (kb_id, limit),
        )

    def active_job(self, kb_id: str) -> dict[str, Any] | None:
        return self._one("SELECT id, status FROM jobs WHERE kb_id = ? AND status IN ('queued', 'running')", (kb_id,))

    # Indexed documents (incremental builds)

    def indexed_documents(self, collection: str) -> dict[str, str]:
        rows = self._all("SELECT uri, content_hash FROM indexed_documents WHERE collection = ?", (collection,))
        return {row["uri"]: row["content_hash"] for row in rows}

    def record_document(
        self, collection: str, uri: str, content_hash: str, chunk_count: int, report: dict[str, Any] | None = None
    ) -> None:
        self._run(
            "INSERT INTO indexed_documents VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (collection, uri) DO UPDATE SET "
            "content_hash = excluded.content_hash, chunk_count = excluded.chunk_count, "
            "indexed_at = excluded.indexed_at, report = excluded.report",
            (collection, uri, content_hash, chunk_count, time.time(), json.dumps(report) if report else None),
        )

    def document_reports(self, collection: str) -> list[dict[str, Any]]:
        rows = self._all(
            "SELECT uri, content_hash, chunk_count, indexed_at, report FROM indexed_documents WHERE collection = ? "
            "ORDER BY uri",
            (collection,),
        )
        for row in rows:
            row["report"] = json.loads(row["report"]) if row["report"] else {}
        return rows

    # Enrichment cache (build-time model calls, keyed by content and model)

    def enrichment_get(self, key: str) -> dict[str, Any] | None:
        row = self._one("SELECT value FROM enrichment_cache WHERE key = ?", (key,))
        return json.loads(row["value"]) if row else None

    def enrichment_put(self, key: str, value: dict[str, Any], kb_id: str | None = None) -> None:
        self._run(
            "INSERT INTO enrichment_cache (key, value, created_at, kb_id) VALUES (?, ?, ?, ?) ON CONFLICT (key) "
            "DO UPDATE SET value = excluded.value, created_at = excluded.created_at, kb_id = excluded.kb_id",
            (key, json.dumps(value), time.time(), kb_id),
        )

    # Chunk edits: hand corrections that survive rebuilds while the document is unchanged

    def chunk_edits(self, kb_id: str, uri: str, content_hash: str) -> dict[int, dict[str, Any]]:
        rows = self._all(
            "SELECT ordinal, text, excluded FROM chunk_edits WHERE kb_id = ? AND uri = ? AND content_hash = ?",
            (kb_id, uri, content_hash),
        )
        return {row["ordinal"]: {"text": row["text"], "excluded": bool(row["excluded"])} for row in rows}

    def edited_documents(self, kb_id: str) -> set[tuple[str, str]]:
        """(uri, content hash) of the documents with corrected or excluded passages."""
        rows = self._all("SELECT DISTINCT uri, content_hash FROM chunk_edits WHERE kb_id = ?", (kb_id,))
        return {(row["uri"], row["content_hash"]) for row in rows}

    def save_chunk_edit(
        self, kb_id: str, uri: str, content_hash: str, ordinal: int, text: str | None, excluded: bool, original: str
    ) -> None:
        self._run(
            "INSERT INTO chunk_edits VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (kb_id, uri, ordinal) DO UPDATE SET "
            "content_hash = excluded.content_hash, text = excluded.text, excluded = excluded.excluded, "
            "original = excluded.original, updated_at = excluded.updated_at",
            (kb_id, uri, content_hash, ordinal, text, int(excluded), original, time.time()),
        )

    def chunk_edit(self, kb_id: str, uri: str, ordinal: int) -> dict[str, Any] | None:
        return self._one(
            "SELECT text, excluded, original FROM chunk_edits WHERE kb_id = ? AND uri = ? AND ordinal = ?",
            (kb_id, uri, ordinal),
        )

    def clear_chunk_edit(self, kb_id: str, uri: str, ordinal: int) -> None:
        self._run("DELETE FROM chunk_edits WHERE kb_id = ? AND uri = ? AND ordinal = ?", (kb_id, uri, ordinal))

    def forget_documents(self, collection: str, uris: list[str] | None = None) -> None:
        if uris is None:
            self._run("DELETE FROM indexed_documents WHERE collection = ?", (collection,))
            return
        with self.transaction() as conn:
            conn.executemany(
                "DELETE FROM indexed_documents WHERE collection = ? AND uri = ?", [(collection, u) for u in uris]
            )

    def collection_stats(self, collection: str) -> dict[str, int]:
        row = self._one(
            "SELECT COUNT(*) AS documents, COALESCE(SUM(chunk_count), 0) AS chunks FROM indexed_documents "
            "WHERE collection = ?",
            (collection,),
        )
        return {"documents": int(row["documents"]), "chunks": int(row["chunks"])} if row else {}

    # Traces

    def insert_trace(self, record: dict[str, Any]) -> None:
        columns = (
            "id",
            "kb_id",
            "config_version",
            "session_id",
            "created_at",
            "outcome",
            "total_ms",
            "ttft_ms",
            "cache_hit",
            "confidence",
            "retries",
            "verify",
            "query",
            "cost",
            "data",
        )
        values = [record[c] if c != "data" else json.dumps(record["data"]) for c in columns]
        placeholders = ", ".join("?" for _ in columns)
        self._run(f"INSERT INTO traces ({', '.join(columns)}) VALUES ({placeholders})", tuple(values))  # noqa: S608

    def list_traces(self, kb_id: str | None, outcome: str | None, limit: int, offset: int) -> list[dict[str, Any]]:
        clauses, params = [], []
        if kb_id:
            clauses.append("kb_id = ?")
            params.append(kb_id)
        if outcome:
            clauses.append("outcome = ?")
            params.append(outcome)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        # WHERE clauses are static strings; every value is a bound parameter.
        return self._all(
            "SELECT id, kb_id, config_version, session_id, created_at, outcome, total_ms, ttft_ms, cache_hit, "  # noqa: S608
            f"confidence, retries, verify, query, cost FROM traces {where} "
            "ORDER BY created_at DESC LIMIT ? OFFSET ?",
            (*params, limit, offset),
        )

    def get_trace(self, trace_id: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM traces WHERE id = ?", (trace_id,))
        if row:
            row["data"] = json.loads(row["data"])
        return row

    def trace_metrics(self, kb_id: str, window: int = 500) -> list[dict[str, Any]]:
        return self._all(
            "SELECT outcome, total_ms, ttft_ms, cache_hit, verify FROM traces WHERE kb_id = ? "
            "ORDER BY created_at DESC LIMIT ?",
            (kb_id, window),
        )

    def slo_rows(self, kb_id: str | None, since: float) -> list[dict[str, Any]]:
        where, params = (
            ("WHERE created_at >= ? AND kb_id = ?", (since, kb_id)) if kb_id else ("WHERE created_at >= ?", (since,))
        )
        return self._all(f"SELECT created_at, outcome, total_ms, ttft_ms FROM traces {where}", params)  # noqa: S608

    def job_status_counts(self) -> dict[str, int]:
        return {
            row["status"]: int(row["n"]) for row in self._all("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status")
        }

    def last_failed_build_time(self) -> float | None:
        row = self._one("SELECT MAX(finished_at) AS t FROM jobs WHERE status = 'failed'")
        return float(row["t"]) if row and row["t"] else None

    def set_feedback(self, kb_id: str, trace_id: str, rating: int | None) -> bool:
        return self._run("UPDATE traces SET feedback = ? WHERE id = ? AND kb_id = ?", (rating, trace_id, kb_id)) > 0

    def gap_rows(self, since: float, limit: int = 5000) -> list[dict[str, Any]]:
        """Recent questions that went unanswered or were rated unhelpful, newest first."""
        return self._all(
            "SELECT kb_id, query, outcome, feedback, created_at FROM traces "
            "WHERE created_at >= ? AND query <> '' AND (outcome = 'abstained' OR feedback = -1) "
            "ORDER BY created_at DESC LIMIT ?",
            (since, limit),
        )

    def purge_traces(self, kb_id: str, older_than: float) -> int:
        return self._run("DELETE FROM traces WHERE kb_id = ? AND created_at < ?", (kb_id, older_than))

    def purge_cache(self, kb_id: str, older_than: float) -> int:
        prefix = f"{kb_id}:"
        query = "DELETE FROM answer_cache WHERE substr(scope, 1, ?) = ? AND last_asked_at < ?"
        return self._run(query, (len(prefix), prefix, older_than))

    def asked_questions(self, kb_id: str) -> list[dict[str, Any]]:
        """Every kept question, oldest first, for export."""
        return self._all(
            "SELECT created_at, query, outcome, total_ms, confidence, feedback, cost, config_version FROM traces "
            "WHERE kb_id = ? ORDER BY created_at",
            (kb_id,),
        )

    def erase_questions(self, kb_id: str) -> None:
        """Everything visitors asked this chatbot and were told: activity, cached answers and conversations."""
        with self.transaction() as conn:
            conn.execute("DELETE FROM traces WHERE kb_id = ?", (kb_id,))
            self._erase_answers(conn, kb_id)

    @staticmethod
    def _erase_answers(conn: Any, kb_id: str) -> None:
        prefix = f"{kb_id}:"
        for table, column in (("answer_cache", "scope"), ("conversation_turns", "session_key")):
            conn.execute(f"DELETE FROM {table} WHERE substr({column}, 1, ?) = ?", (len(prefix), prefix))  # noqa: S608

    # Folders only some people may see

    def access_rules(self, kb_id: str) -> list[dict[str, Any]]:
        rows = self._all("SELECT folder, people FROM access_rules WHERE kb_id = ? ORDER BY folder", (kb_id,))
        return [{"folder": row["folder"], "people": json.loads(row["people"])} for row in rows]

    def set_access_rules(self, kb_id: str, rules: dict[str, list[str]]) -> None:
        with self.transaction() as conn:
            conn.execute("DELETE FROM access_rules WHERE kb_id = ?", (kb_id,))
            for folder, people in rules.items():
                conn.execute("INSERT INTO access_rules VALUES (?, ?, ?)", (kb_id, folder, json.dumps(people)))

    # Golden sets and their runs

    def get_golden(self, kb_id: str) -> dict[str, Any] | None:
        row = self._one("SELECT items, updated_at FROM golden_sets WHERE kb_id = ?", (kb_id,))
        return {"items": json.loads(row["items"]), "updated_at": row["updated_at"]} if row else None

    def set_golden(self, kb_id: str, items: list[dict[str, Any]]) -> None:
        self._run(
            "INSERT INTO golden_sets (kb_id, items, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(kb_id) DO UPDATE SET items = excluded.items, updated_at = excluded.updated_at",
            (kb_id, json.dumps(items), time.time()),
        )

    def add_eval_run(self, kb_id: str, report: dict[str, Any], reason: str, keep: int = 20) -> dict[str, Any]:
        ran_at = time.time()
        with self.transaction() as conn:
            run = conn.execute(
                "INSERT INTO eval_runs (kb_id, version, ran_at, reason, report) VALUES (?, ?, ?, ?, ?) RETURNING id",
                (kb_id, report["version"], ran_at, reason, json.dumps(report)),
            ).fetchone()
            conn.execute(
                "DELETE FROM eval_runs WHERE kb_id = ? AND id NOT IN "
                "(SELECT id FROM eval_runs WHERE kb_id = ? ORDER BY id DESC LIMIT ?)",
                (kb_id, kb_id, keep),
            )
        return {**report, "id": run["id"], "ran_at": ran_at, "reason": reason}

    def list_eval_runs(self, kb_id: str, limit: int = 10) -> list[dict[str, Any]]:
        rows = self._all(
            "SELECT id, ran_at, reason, report FROM eval_runs WHERE kb_id = ? ORDER BY id DESC LIMIT ?", (kb_id, limit)
        )
        return [{**json.loads(row.pop("report")), **row} for row in rows]

    # Answer cache

    def cache_rows(self, scope: str, limit: int) -> list[dict[str, Any]]:
        """The active cache: the ``limit`` most-asked questions in scope (ties: most recent)."""
        return self._all(
            "SELECT * FROM answer_cache WHERE scope = ? ORDER BY asks DESC, last_asked_at DESC, rowid DESC LIMIT ?",
            (scope, limit),
        )

    def cache_touch(self, scope: str, question_key: str) -> None:
        self._run(
            "UPDATE answer_cache SET asks = asks + 1, last_asked_at = ? WHERE scope = ? AND question_key = ?",
            (time.time(), scope, question_key),
        )

    def cache_record(
        self,
        scope: str,
        question_key: str,
        question: str,
        embedding: list[float] | None,
        answer: str,
        citations: list[dict[str, Any]],
        history: int,
    ) -> None:
        with self.transaction() as conn:
            conn.execute(
                """INSERT INTO answer_cache VALUES (?, ?, ?, ?, ?, ?, 1, ?)
                   ON CONFLICT (scope, question_key) DO UPDATE SET asks = answer_cache.asks + 1,
                       answer = excluded.answer, citations = excluded.citations, embedding = excluded.embedding,
                       last_asked_at = excluded.last_asked_at""",
                (
                    scope,
                    question_key,
                    question,
                    json.dumps(embedding) if embedding else None,
                    answer,
                    json.dumps(citations),
                    time.time(),
                ),
            )
            conn.execute(
                """DELETE FROM answer_cache WHERE scope = ? AND question_key NOT IN (
                       SELECT question_key FROM answer_cache WHERE scope = ?
                       ORDER BY asks DESC, last_asked_at DESC, rowid DESC LIMIT ?)""",
                (scope, scope, history),
            )

    def cache_stats(self, scope_prefix: str, capacity: int) -> dict[str, Any]:
        rows = self._all(
            "SELECT question, asks FROM answer_cache WHERE scope LIKE ? "
            "ORDER BY asks DESC, last_asked_at DESC, rowid DESC",
            (scope_prefix + "%",),
        )
        return {"history_size": len(rows), "cache_size": min(capacity, len(rows)), "top": rows[:capacity]}

    # People, sessions and the audit log

    def user_count(self) -> int:
        row = self._one("SELECT COUNT(*) AS n FROM users")
        return int(row["n"]) if row else 0

    def owner_count(self) -> int:
        row = self._one("SELECT COUNT(*) AS n FROM users WHERE role = 'owner' AND disabled = 0")
        return int(row["n"]) if row else 0

    def create_user(
        self,
        email: str,
        role: str,
        name: str = "",
        password_hash: str | None = None,
        invite: tuple[str, float] | None = None,
    ) -> str:
        user_id = "user_" + uuid.uuid4().hex[:12]
        self._run(
            "INSERT INTO users (id, email, name, role, password_hash, invite_hash, invite_expires, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (user_id, email, name, role, password_hash, *(invite or (None, None)), time.time()),
        )
        return user_id

    def list_users(self) -> list[dict[str, Any]]:
        return self._all(f"SELECT {USER_FIELDS} FROM users ORDER BY created_at")  # noqa: S608

    def get_user(self, user_id: str) -> dict[str, Any] | None:
        return self._one(f"SELECT {USER_FIELDS} FROM users WHERE id = ?", (user_id,))  # noqa: S608

    def user_login(self, email: str) -> dict[str, Any] | None:
        """The row a sign-in checks: only people who joined and are not disabled."""
        return self._one(
            "SELECT id, password_hash FROM users WHERE email = ? AND disabled = 0 AND password_hash IS NOT NULL",
            (email,),
        )

    def user_by_email(self, email: str) -> dict[str, Any] | None:
        return self._one(f"SELECT {USER_FIELDS} FROM users WHERE email = ?", (email,))  # noqa: S608

    def user_by_invite(self, invite_hash: str) -> dict[str, Any] | None:
        return self._one(
            f"SELECT {USER_FIELDS} FROM users WHERE invite_hash = ? AND invite_expires > ? AND disabled = 0",  # noqa: S608
            (invite_hash, time.time()),
        )

    def update_user(self, user_id: str, **fields: Any) -> None:
        allowed = {"name", "role", "password_hash", "invite_hash", "invite_expires", "disabled"}
        assert set(fields) <= allowed, fields
        assignments = ", ".join(f"{name} = ?" for name in fields)
        self._run(f"UPDATE users SET {assignments} WHERE id = ?", (*fields.values(), user_id))  # noqa: S608

    def delete_user(self, user_id: str) -> None:
        self._run("DELETE FROM users WHERE id = ?", (user_id,))

    def create_session(self, token_hash: str, user_id: str, expires_at: float) -> None:
        with self.transaction() as conn:
            conn.execute("DELETE FROM sessions WHERE expires_at < ?", (time.time(),))
            conn.execute("INSERT INTO sessions VALUES (?, ?, ?)", (token_hash, user_id, expires_at))

    def create_sign_in_service(
        self, kind: str, issuer: str, client_id: str, secret: str, app_url: str, domains: list[str]
    ) -> str:
        service_id = "sso_" + uuid.uuid4().hex[:10]
        self._run(
            "INSERT INTO sign_in_services VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (service_id, kind, issuer, client_id, secret, app_url, json.dumps(domains), time.time()),
        )
        return service_id

    def list_sign_in_services(self) -> list[dict[str, Any]]:
        rows = self._all("SELECT * FROM sign_in_services ORDER BY created_at")
        return [{**row, "domains": json.loads(row["domains"])} for row in rows]

    def delete_sign_in_service(self, service_id: str) -> bool:
        return self._run("DELETE FROM sign_in_services WHERE id = ?", (service_id,)) > 0

    def user_by_identity(self, service_id: str, subject: str) -> dict[str, Any] | None:
        return self._one(
            f"SELECT {USER_FIELDS} FROM users WHERE id = "  # noqa: S608
            "(SELECT user_id FROM sign_in_identities WHERE service_id = ? AND subject = ?)",
            (service_id, subject),
        )

    def has_identity(self, service_id: str, user_id: str) -> bool:
        query = "SELECT 1 AS n FROM sign_in_identities WHERE service_id = ? AND user_id = ?"
        return self._one(query, (service_id, user_id)) is not None

    def add_identity(self, service_id: str, subject: str, user_id: str) -> None:
        self._run("INSERT INTO sign_in_identities VALUES (?, ?, ?)", (service_id, subject, user_id))

    def create_api_key(
        self, name: str, token_hash: str, prefix: str, kb_id: str | None, scope: str, created_by: str
    ) -> str:
        key_id = "key_" + uuid.uuid4().hex[:10]
        self._run(
            "INSERT INTO api_keys VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)",
            (key_id, name, token_hash, prefix, kb_id, scope, created_by, time.time()),
        )
        return key_id

    def list_api_keys(self) -> list[dict[str, Any]]:
        return self._all(
            "SELECT id, name, prefix, kb_id, scope, created_by, created_at, last_used_at FROM api_keys "
            "ORDER BY created_at"
        )

    def api_key_by_hash(self, token_hash: str) -> dict[str, Any] | None:
        row = self._one("SELECT id, name, kb_id, scope, last_used_at FROM api_keys WHERE token_hash = ?", (token_hash,))
        if row and (row["last_used_at"] or 0) < time.time() - 60:  # at most one write a minute per key
            self._run("UPDATE api_keys SET last_used_at = ? WHERE id = ?", (time.time(), row["id"]))
        return row

    def delete_api_key(self, key_id: str) -> bool:
        return self._run("DELETE FROM api_keys WHERE id = ?", (key_id,)) > 0

    def session_user(self, token_hash: str) -> dict[str, Any] | None:
        return self._one(
            "SELECT u.id, u.email, u.name, u.role FROM sessions s JOIN users u ON u.id = s.user_id "
            "WHERE s.token_hash = ? AND s.expires_at > ? AND u.disabled = 0",
            (token_hash, time.time()),
        )

    def end_sessions(self, *, token_hash: str | None = None, user_id: str | None = None) -> None:
        if token_hash:
            self._run("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
        if user_id:
            self._run("DELETE FROM sessions WHERE user_id = ?", (user_id,))

    def audit(self, actor: str, action: str, target: str | None, status: int) -> None:
        self._run(
            "INSERT INTO audit_log (at, actor, action, target, status) VALUES (?, ?, ?, ?, ?)",
            (time.time(), actor, action, target, status),
        )

    def purge_audit(self, older_than: float) -> int:
        return self._run("DELETE FROM audit_log WHERE at < ?", (older_than,))

    def audit_log(self, limit: int, offset: int = 0) -> list[dict[str, Any]]:
        return self._all("SELECT * FROM audit_log ORDER BY id DESC LIMIT ? OFFSET ?", (limit, offset))

    # Model connections

    def create_connection(self, kind: str, name: str, base_url: str, api_key: str | None, key_hint: str | None) -> str:
        connection_id = "conn_" + uuid.uuid4().hex[:10]
        self._run(
            "INSERT INTO model_connections VALUES (?, ?, ?, ?, ?, ?, ?)",
            (connection_id, kind, name, base_url, api_key, key_hint, time.time()),
        )
        return connection_id

    def model_price(self, provider: str, model: str) -> dict[str, float] | None:
        return self._one("SELECT input, output FROM model_prices WHERE provider = ? AND model = ?", (provider, model))

    def set_model_price(self, provider: str, model: str, price: tuple[float, float] | None) -> None:
        if price is None:
            self._run("DELETE FROM model_prices WHERE provider = ? AND model = ?", (provider, model))
        else:
            self._run(
                "INSERT INTO model_prices VALUES (?, ?, ?, ?) ON CONFLICT (provider, model) "
                "DO UPDATE SET input = excluded.input, output = excluded.output",
                (provider, model, *price),
            )

    def costs(self, since: float) -> list[dict[str, Any]]:
        """What each chatbot's answers cost since a time; questions counts only the ones that had a price."""
        return self._all(
            "SELECT kb_id, COUNT(cost) AS questions, SUM(cost) AS cost FROM traces "
            "WHERE created_at >= ? AND cost IS NOT NULL GROUP BY kb_id ORDER BY SUM(cost) DESC",
            (since,),
        )

    def list_connections(self) -> list[dict[str, Any]]:
        return self._all("SELECT * FROM model_connections ORDER BY created_at")

    def get_connection(self, connection_id: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM model_connections WHERE id = ?", (connection_id,))

    def delete_connection(self, connection_id: str) -> bool:
        return self._run("DELETE FROM model_connections WHERE id = ?", (connection_id,)) > 0

    # Connector accounts

    def create_source_account(self, kind: str, name: str, settings: dict[str, str], secret: str, hint: str) -> str:
        account_id = "acct_" + uuid.uuid4().hex[:10]
        self._run(
            "INSERT INTO source_accounts VALUES (?, ?, ?, ?, ?, ?, ?)",
            (account_id, kind, name, json.dumps(settings), secret, hint, time.time()),
        )
        return account_id

    def list_source_accounts(self) -> list[dict[str, Any]]:
        rows = self._all("SELECT id, kind, name, settings, hint, created_at FROM source_accounts ORDER BY created_at")
        return [{**row, "settings": json.loads(row["settings"])} for row in rows]

    def get_source_account(self, account_id: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM source_accounts WHERE id = ?", (account_id,))
        return {**row, "settings": json.loads(row["settings"])} if row else None

    def delete_source_account(self, account_id: str) -> bool:
        return self._run("DELETE FROM source_accounts WHERE id = ?", (account_id,)) > 0

    # Conversation memory and rate limits (in the database, so every API process shares them)

    def turns(self, session_key: str, limit: int, since: float) -> list[tuple[str, str]]:
        rows = self._all(
            "SELECT question, answer FROM conversation_turns WHERE session_key = ? AND at >= ? "
            "ORDER BY at DESC, rowid DESC LIMIT ?",
            (session_key, since, limit),
        )
        return [(row["question"], row["answer"]) for row in reversed(rows)]

    def add_turn(self, session_key: str, question: str, answer: str, keep: int) -> None:
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO conversation_turns VALUES (?, ?, ?, ?)", (session_key, time.time(), question, answer)
            )
            conn.execute(
                "DELETE FROM conversation_turns WHERE session_key = ? AND rowid NOT IN (SELECT rowid FROM "
                "conversation_turns WHERE session_key = ? ORDER BY at DESC, rowid DESC LIMIT ?)",
                (session_key, session_key, keep),
            )

    def clear_turns(self, session_key: str) -> None:
        self._run("DELETE FROM conversation_turns WHERE session_key = ?", (session_key,))

    def rate_allow(self, key: str, limit: int, window_s: float, now: float | None = None) -> bool:
        """At most ``limit`` hits per ``key`` in any sliding window; one transaction, so processes can't race."""
        now = time.time() if now is None else now
        with self.transaction() as conn:
            conn.execute("DELETE FROM rate_hits WHERE key = ? AND at <= ?", (key, now - window_s))
            if conn.execute("SELECT COUNT(*) AS n FROM rate_hits WHERE key = ?", (key,)).fetchone()["n"] >= limit:
                return False
            conn.execute("INSERT INTO rate_hits VALUES (?, ?)", (key, now))
        return True

    def purge_ephemeral(self, turns_before: float, hits_before: float) -> None:
        """Expired memory, rate-limit hits of idle visitors and expired sign-in sessions."""
        with self.transaction() as conn:
            conn.execute("DELETE FROM conversation_turns WHERE at < ?", (turns_before,))
            conn.execute("DELETE FROM rate_hits WHERE at < ?", (hits_before,))
            conn.execute("DELETE FROM sessions WHERE expires_at < ?", (time.time(),))


def open_database(settings: Settings) -> Database:
    """PostgreSQL when an address is set, otherwise a file in the state folder."""
    if not settings.database_url:
        return Database(settings.db_path)
    try:
        from ragkit.postgres import PostgresDatabase
    except ImportError as exc:
        raise RuntimeError("RAG_DATABASE_URL needs the 'postgres' extra: uv sync --extra postgres") from exc
    return PostgresDatabase(settings.database_url)


class JobConflictError(Exception):
    """A build is already queued or running for this knowledge base."""

    def __init__(self, job_id: str) -> None:
        super().__init__(f"job {job_id} is already active")
        self.job_id = job_id
