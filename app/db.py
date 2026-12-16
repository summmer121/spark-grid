from __future__ import annotations

import json
import re
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator

from .credential_store import CredentialCipher


SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'admin',
    created_at INTEGER NOT NULL,
    last_login INTEGER
);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    csrf_token TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    remote_addr TEXT,
    user_agent TEXT
);

CREATE TABLE IF NOT EXISTS nodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    host TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    ssh_port INTEGER NOT NULL DEFAULT 22,
    ssh_user TEXT NOT NULL DEFAULT '',
    ssh_key_path TEXT NOT NULL DEFAULT '',
    ssh_password_ciphertext TEXT NOT NULL DEFAULT '',
    group_name TEXT NOT NULL DEFAULT '未分组',
    tags TEXT NOT NULL DEFAULT '[]',
    enabled INTEGER NOT NULL DEFAULT 1,
    last_status TEXT NOT NULL DEFAULT 'unknown',
    last_seen INTEGER,
    last_latency_ms REAL,
    last_error TEXT NOT NULL DEFAULT '',
    last_error_at INTEGER,
    latest_metrics TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS metrics_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    node_id INTEGER NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
    ts INTEGER NOT NULL,
    cpu REAL,
    memory REAL,
    gpu REAL,
    temperature REAL,
    load_1 REAL,
    rx_rate REAL,
    tx_rate REAL
);
CREATE INDEX IF NOT EXISTS idx_metrics_node_ts
    ON metrics_history(node_id, ts DESC);
CREATE INDEX IF NOT EXISTS idx_metrics_ts
    ON metrics_history(ts DESC);

CREATE TABLE IF NOT EXISTS model_throughput_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    process_started_at TEXT NOT NULL,
    engine TEXT NOT NULL,
    prefill_tokens_per_sec REAL,
    decode_tokens_per_sec REAL,
    running_requests REAL,
    queued_requests REAL,
    pending_tokens REAL,
    full_token_usage_pct REAL,
    accept_rate_pct REAL,
    prefix_cache_hit_rate_pct REAL
);

CREATE INDEX IF NOT EXISTS idx_model_throughput_started_ts
    ON model_throughput_history(process_started_at, ts DESC);

CREATE TABLE IF NOT EXISTS discovered_nodes (
    host TEXT PRIMARY KEY,
    machine_id TEXT,
    name TEXT,
    ssh_port INTEGER NOT NULL DEFAULT 22,
    ssh_user TEXT NOT NULL DEFAULT '',
    ssh_key_path TEXT NOT NULL DEFAULT '',
    ssh_password_ciphertext TEXT NOT NULL DEFAULT '',
    info TEXT NOT NULL,
    first_seen INTEGER NOT NULL,
    last_seen INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    user_id INTEGER,
    username TEXT,
    action TEXT NOT NULL,
    target TEXT,
    detail TEXT,
    remote_addr TEXT
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_logs(ts DESC);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS aigc_config (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    endpoint TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    api_key_ciphertext TEXT NOT NULL DEFAULT '',
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS model_download_tasks (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    repo_id TEXT NOT NULL,
    revision TEXT NOT NULL DEFAULT '',
    endpoint TEXT NOT NULL DEFAULT '',
    target_host TEXT NOT NULL,
    target_port INTEGER NOT NULL DEFAULT 22,
    target_user TEXT NOT NULL DEFAULT '',
    target_path TEXT NOT NULL,
    status TEXT NOT NULL,
    total_bytes INTEGER NOT NULL DEFAULT 0,
    downloaded_bytes INTEGER NOT NULL DEFAULT 0,
    speed_bps REAL NOT NULL DEFAULT 0,
    eta_seconds INTEGER,
    files_done INTEGER NOT NULL DEFAULT 0,
    files_total INTEGER NOT NULL DEFAULT 0,
    remote_pid INTEGER NOT NULL DEFAULT 0,
    remote_state TEXT NOT NULL DEFAULT '',
    remote_log TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    started_at INTEGER,
    updated_at INTEGER NOT NULL,
    finished_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_model_download_tasks_created
    ON model_download_tasks(created_at DESC);
"""


def _now() -> int:
    return int(time.time())


def _json_load(value: str | None, default: Any) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def sanitize_error_message(value: Any, limit: int = 500) -> str:
    text = str(value or "").strip()
    text = re.sub(
        r"-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----",
        "[private key redacted]",
        text,
        flags=re.DOTALL,
    )
    text = re.sub(
        r"(?i)\b(password|passwd|passphrase|token|authorization)\b"
        r"(\s*[:=]\s*)([^\s,;]+)",
        r"\1\2[redacted]",
        text,
    )
    text = re.sub(r"(?i)(bearer\s+)[^\s,;]+", r"\1[redacted]", text)
    if len(text) > limit:
        text = text[-limit:]
    return text


class Database:
    def __init__(
        self,
        path: Path,
        credential_key_path: Path | None = None,
        timeout_seconds: float = 15,
    ):
        self.path = path
        self.timeout_seconds = max(0.1, float(timeout_seconds))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.credential_cipher = CredentialCipher(
            credential_key_path or self.path.parent / "ssh-secret.key"
        )
        self.initialize()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=self.timeout_seconds)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        try:
            yield connection
            connection.commit()
        finally:
            connection.close()

    def initialize(self) -> None:
        with self.connect() as connection:
            connection.executescript(SCHEMA)
            self._ensure_column(connection, "nodes", "ssh_user", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(connection, "nodes", "ssh_key_path", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(
                connection,
                "nodes",
                "ssh_password_ciphertext",
                "TEXT NOT NULL DEFAULT ''",
            )
            self._ensure_column(
                connection, "nodes", "last_error", "TEXT NOT NULL DEFAULT ''"
            )
            self._ensure_column(connection, "nodes", "last_error_at", "INTEGER")
            self._ensure_column(
                connection, "metrics_history", "load_1", "REAL"
            )
            for column in (
                "running_requests",
                "queued_requests",
                "pending_tokens",
                "full_token_usage_pct",
                "accept_rate_pct",
                "prefix_cache_hit_rate_pct",
            ):
                self._ensure_column(
                    connection, "model_throughput_history", column, "REAL"
                )
            self._ensure_column(
                connection, "discovered_nodes", "ssh_user", "TEXT NOT NULL DEFAULT ''"
            )
            self._ensure_column(
                connection, "discovered_nodes", "ssh_key_path", "TEXT NOT NULL DEFAULT ''"
            )
            self._ensure_column(
                connection,
                "discovered_nodes",
                "ssh_password_ciphertext",
                "TEXT NOT NULL DEFAULT ''",
            )

    @staticmethod
    def _ensure_column(
        connection: sqlite3.Connection, table: str, column: str, definition: str
    ) -> None:
        columns = {
            row["name"] for row in connection.execute(f"PRAGMA table_info({table})")
        }
        if column not in columns:
            connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def count_users(self) -> int:
        with self.connect() as connection:
            row = connection.execute("SELECT COUNT(*) AS count FROM users").fetchone()
        return int(row["count"])

    def get_user_by_username(self, username: str) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM users WHERE username = ?", (username,)
            ).fetchone()
        return dict(row) if row else None

    def create_user(self, username: str, password_hash: str) -> dict[str, Any]:
        timestamp = _now()
        with self.connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO users(username, password_hash, role, created_at)
                VALUES (?, ?, 'admin', ?)
                """,
                (username, password_hash, timestamp),
            )
            user_id = int(cursor.lastrowid)
        return {
            "id": user_id,
            "username": username,
            "role": "admin",
            "created_at": timestamp,
        }

    def mark_login(self, user_id: int) -> None:
        with self.connect() as connection:
            connection.execute(
                "UPDATE users SET last_login = ? WHERE id = ?", (_now(), user_id)
            )

    def create_session(
        self,
        token_hash: str,
        user_id: int,
        csrf_token: str,
        expires_at: int,
        remote_addr: str,
        user_agent: str,
    ) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO sessions(
                    token_hash, user_id, csrf_token, created_at, expires_at,
                    remote_addr, user_agent
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    token_hash,
                    user_id,
                    csrf_token,
                    _now(),
                    expires_at,
                    remote_addr,
                    user_agent[:300],
                ),
            )

    def get_session(self, token_hash: str) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT s.*, u.username, u.role
                FROM sessions s
                JOIN users u ON u.id = s.user_id
                WHERE s.token_hash = ? AND s.expires_at > ?
                """,
                (token_hash, _now()),
            ).fetchone()
        return dict(row) if row else None

    def delete_session(self, token_hash: str) -> None:
        with self.connect() as connection:
            connection.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))

    def purge_expired_sessions(self) -> None:
        with self.connect() as connection:
            connection.execute("DELETE FROM sessions WHERE expires_at <= ?", (_now(),))

    def list_nodes(self) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM nodes ORDER BY group_name, name, id"
            ).fetchall()
        return [self._node_row(row) for row in rows]

    def get_node(self, node_id: int) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM nodes WHERE id = ?", (node_id,)
            ).fetchone()
        return self._node_row(row) if row else None

    def get_node_by_host(self, host: str) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM nodes WHERE host = ?", (host,)
            ).fetchone()
        return self._node_row(row) if row else None

    def get_node_credentials(self, node_id: int) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM nodes WHERE id = ?", (node_id,)
            ).fetchone()
        if not row:
            return None
        item = dict(row)
        item["ssh_password"] = self.credential_cipher.decrypt(
            item.pop("ssh_password_ciphertext", "")
        )
        return item

    def add_node(
        self,
        host: str,
        name: str,
        ssh_port: int = 22,
        ssh_user: str = "",
        ssh_key_path: str = "",
        ssh_password: str | None = None,
        group_name: str = "未分组",
        tags: Iterable[str] = (),
    ) -> dict[str, Any]:
        timestamp = _now()
        tag_json = json.dumps(list(dict.fromkeys(tags)), ensure_ascii=False)
        password_ciphertext = self.credential_cipher.encrypt(ssh_password)
        with self.connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO nodes(
                    host, name, ssh_port, ssh_user, ssh_key_path,
                    ssh_password_ciphertext, group_name, tags, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    host,
                    name,
                    ssh_port,
                    ssh_user,
                    ssh_key_path,
                    password_ciphertext,
                    group_name,
                    tag_json,
                    timestamp,
                    timestamp,
                ),
            )
            node_id = int(cursor.lastrowid)
        return self.get_node(node_id) or {}

    def update_node(self, node_id: int, fields: dict[str, Any]) -> dict[str, Any] | None:
        allowed = {
            "name",
            "host",
            "ssh_port",
            "ssh_user",
            "ssh_key_path",
            "ssh_password",
            "clear_ssh_password",
            "group_name",
            "tags",
            "enabled",
        }
        updates: list[str] = []
        values: list[Any] = []
        for key, value in fields.items():
            if key not in allowed:
                continue
            if key == "ssh_password":
                if not value:
                    continue
                updates.append("ssh_password_ciphertext = ?")
                values.append(self.credential_cipher.encrypt(str(value)))
                continue
            if key == "clear_ssh_password":
                if value:
                    updates.append("ssh_password_ciphertext = ?")
                    values.append("")
                continue
            if key == "tags":
                value = json.dumps(value if isinstance(value, list) else [], ensure_ascii=False)
            if key == "enabled":
                value = 1 if value else 0
            updates.append(f"{key} = ?")
            values.append(value)
        if not updates:
            return self.get_node(node_id)
        updates.append("updated_at = ?")
        values.append(_now())
        values.append(node_id)
        with self.connect() as connection:
            connection.execute(
                f"UPDATE nodes SET {', '.join(updates)} WHERE id = ?", values
            )
        return self.get_node(node_id)

    def set_nodes_enabled(self, node_ids: list[int], enabled: bool) -> int:
        if not node_ids:
            return 0
        placeholders = ",".join("?" for _ in node_ids)
        with self.connect() as connection:
            cursor = connection.execute(
                f"UPDATE nodes SET enabled = ?, updated_at = ? WHERE id IN ({placeholders})",
                [1 if enabled else 0, _now(), *node_ids],
            )
        return int(cursor.rowcount)

    def delete_nodes(self, node_ids: list[int]) -> int:
        if not node_ids:
            return 0
        placeholders = ",".join("?" for _ in node_ids)
        with self.connect() as connection:
            cursor = connection.execute(
                f"DELETE FROM nodes WHERE id IN ({placeholders})", node_ids
            )
        return int(cursor.rowcount)

    def save_metrics(
        self,
        node_id: int,
        metrics: dict[str, Any],
        latency_ms: float,
    ) -> None:
        timestamp = _now()
        resources = metrics.get("resources", {})
        gpu_util = None
        gpus = metrics.get("gpus", [])
        if gpus:
            values = [gpu.get("utilization") for gpu in gpus]
            values = [value for value in values if isinstance(value, (int, float))]
            gpu_util = sum(values) / len(values) if values else None
        compact = metrics.get("compact", {})
        with self.connect() as connection:
            connection.execute(
                """
                UPDATE nodes
                SET last_status = 'online', last_seen = ?, last_latency_ms = ?,
                    latest_metrics = ?, last_error = '', last_error_at = NULL,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    timestamp,
                    latency_ms,
                    json.dumps(metrics, ensure_ascii=False, separators=(",", ":")),
                    timestamp,
                    node_id,
                ),
            )
            connection.execute(
                """
                INSERT INTO metrics_history(
                    node_id, ts, cpu, memory, gpu, temperature, load_1,
                    rx_rate, tx_rate
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    node_id,
                    timestamp,
                    compact.get("cpu", resources.get("cpu_percent")),
                    compact.get("memory", resources.get("memory_percent")),
                    compact.get("gpu", gpu_util),
                    compact.get("temperature", resources.get("temperature_max")),
                    resources.get("load_1"),
                    compact.get("rx_rate", resources.get("rx_rate")),
                    compact.get("tx_rate", resources.get("tx_rate")),
                ),
            )

    def record_node_error(self, node_id: int, error: Any) -> str:
        message = sanitize_error_message(error)
        timestamp = _now()
        with self.connect() as connection:
            connection.execute(
                """
                UPDATE nodes
                SET last_error = ?, last_error_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (message, timestamp, timestamp, node_id),
            )
        return message

    def record_model_throughput(
        self,
        process_started_at: str,
        engine: str,
        prefill_tokens_per_sec: float | None,
        decode_tokens_per_sec: float | None,
        timestamp: int | None = None,
        metrics: dict[str, Any] | None = None,
    ) -> None:
        def numeric(name: str) -> float | None:
            value = (metrics or {}).get(name)
            if value is None or isinstance(value, bool):
                return None
            try:
                parsed = float(value)
            except (TypeError, ValueError):
                return None
            return parsed if parsed == parsed else None

        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO model_throughput_history(
                    ts, process_started_at, engine,
                    prefill_tokens_per_sec, decode_tokens_per_sec,
                    running_requests, queued_requests, pending_tokens,
                    full_token_usage_pct, accept_rate_pct,
                    prefix_cache_hit_rate_pct
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    timestamp if timestamp is not None else _now(),
                    process_started_at,
                    engine,
                    prefill_tokens_per_sec,
                    decode_tokens_per_sec,
                    numeric("running_requests"),
                    numeric("queued_requests"),
                    numeric("pending_tokens"),
                    numeric("full_token_usage_pct"),
                    numeric("accept_rate_pct"),
                    numeric("prefix_cache_hit_rate_pct"),
                ),
            )

    def load_model_throughput_history(
        self,
        process_started_at: str,
        minutes: int = 30,
        buckets: int = 30,
        now: int | None = None,
    ) -> dict[str, Any]:
        current = now if now is not None else _now()
        bucket_seconds = max(1, minutes * 60 // max(1, buckets))
        current_bucket = current - current % bucket_seconds
        start_bucket = current_bucket - (buckets - 1) * bucket_seconds
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT
                    CAST(ts / ? AS INTEGER) * ? AS bucket_ts,
                    AVG(prefill_tokens_per_sec) AS prefill_tokens_per_sec,
                    AVG(decode_tokens_per_sec) AS decode_tokens_per_sec,
                    AVG(running_requests) AS running_requests,
                    AVG(queued_requests) AS queued_requests,
                    AVG(pending_tokens) AS pending_tokens,
                    AVG(full_token_usage_pct) AS full_token_usage_pct,
                    AVG(accept_rate_pct) AS accept_rate_pct,
                    AVG(prefix_cache_hit_rate_pct) AS prefix_cache_hit_rate_pct
                FROM model_throughput_history
                WHERE process_started_at = ? AND ts >= ?
                GROUP BY CAST(ts / ? AS INTEGER)
                ORDER BY bucket_ts
                """,
                (
                    bucket_seconds,
                    bucket_seconds,
                    process_started_at,
                    start_bucket,
                    bucket_seconds,
                ),
            ).fetchall()
        by_bucket = {int(row["bucket_ts"]): dict(row) for row in rows}

        def rounded(value: Any) -> float | None:
            return round(float(value), 2) if value is not None else None

        points = []
        for index in range(buckets):
            bucket_ts = start_bucket + index * bucket_seconds
            row = by_bucket.get(bucket_ts, {})
            points.append(
                {
                    "ts": bucket_ts,
                    "prefill_tokens_per_sec": rounded(row.get("prefill_tokens_per_sec")),
                    "decode_tokens_per_sec": rounded(row.get("decode_tokens_per_sec")),
                    "running_requests": rounded(row.get("running_requests")),
                    "queued_requests": rounded(row.get("queued_requests")),
                    "pending_tokens": rounded(row.get("pending_tokens")),
                    "full_token_usage_pct": rounded(row.get("full_token_usage_pct")),
                    "accept_rate_pct": rounded(row.get("accept_rate_pct")),
                    "prefix_cache_hit_rate_pct": rounded(row.get("prefix_cache_hit_rate_pct")),
                }
            )
        return {
            "window_minutes": minutes,
            "bucket_seconds": bucket_seconds,
            "process_started_at": process_started_at,
            "points": points,
        }

    def load_model_metric_history(
        self,
        process_started_at: str,
        metric: str,
        minutes: int = 30,
        buckets: int = 120,
        now: int | None = None,
    ) -> dict[str, Any]:
        columns = {
            "running": "running_requests",
            "queue": "queued_requests",
            "prefill": "prefill_tokens_per_sec",
            "decode": "decode_tokens_per_sec",
            "pending": "pending_tokens",
            "kv": "full_token_usage_pct",
            "accept": "accept_rate_pct",
            "cached": "prefix_cache_hit_rate_pct",
        }
        column = columns.get(str(metric))
        if not column:
            raise ValueError("不支持的模型指标")
        minutes = max(1, int(minutes))
        buckets = max(2, int(buckets))
        current = now if now is not None else _now()
        bucket_seconds = max(1, (minutes * 60 + buckets - 1) // buckets)
        current_bucket = current - current % bucket_seconds
        start_bucket = current_bucket - (buckets - 1) * bucket_seconds
        result: dict[str, Any] = {
            "metric": metric,
            "window_minutes": minutes,
            "bucket_seconds": bucket_seconds,
            "process_started_at": process_started_at,
            "points": [],
            "peak": None,
            "latest": None,
            "average": None,
            "sample_count": 0,
        }
        if not process_started_at:
            return result
        with self.connect() as connection:
            rows = connection.execute(
                f"""
                SELECT
                    CAST(ts / ? AS INTEGER) * ? AS bucket_ts,
                    AVG({column}) AS value
                FROM model_throughput_history
                WHERE process_started_at = ? AND ts >= ? AND ts <= ?
                  AND {column} IS NOT NULL
                GROUP BY CAST(ts / ? AS INTEGER)
                ORDER BY bucket_ts
                """,
                (
                    bucket_seconds,
                    bucket_seconds,
                    process_started_at,
                    start_bucket,
                    current,
                    bucket_seconds,
                ),
            ).fetchall()
            summary = connection.execute(
                f"""
                SELECT
                    COUNT({column}) AS sample_count,
                    AVG({column}) AS average
                FROM model_throughput_history
                WHERE process_started_at = ? AND ts >= ? AND ts <= ?
                  AND {column} IS NOT NULL
                """,
                (process_started_at, start_bucket, current),
            ).fetchone()
            peak_row = connection.execute(
                f"""
                SELECT ts, {column} AS value
                FROM model_throughput_history
                WHERE process_started_at = ? AND ts >= ? AND ts <= ?
                  AND {column} IS NOT NULL
                ORDER BY {column} DESC, ts DESC
                LIMIT 1
                """,
                (process_started_at, start_bucket, current),
            ).fetchone()
            latest_row = connection.execute(
                f"""
                SELECT ts, {column} AS value
                FROM model_throughput_history
                WHERE process_started_at = ? AND ts >= ? AND ts <= ?
                  AND {column} IS NOT NULL
                ORDER BY ts DESC
                LIMIT 1
                """,
                (process_started_at, start_bucket, current),
            ).fetchone()
        by_bucket = {
            int(row["bucket_ts"]): round(float(row["value"]), 2) for row in rows
        }
        points = []
        for index in range(buckets):
            bucket_ts = start_bucket + index * bucket_seconds
            points.append({"ts": bucket_ts, "value": by_bucket.get(bucket_ts)})
        result.update(
            {
                "points": points,
                "peak": (
                    {
                        "ts": int(peak_row["ts"]),
                        "value": round(float(peak_row["value"]), 2),
                    }
                    if peak_row is not None and peak_row["value"] is not None
                    else None
                ),
                "latest": (
                    {
                        "ts": int(latest_row["ts"]),
                        "value": round(float(latest_row["value"]), 2),
                    }
                    if latest_row is not None and latest_row["value"] is not None
                    else None
                ),
                "average": (
                    round(float(summary["average"]), 2)
                    if summary is not None and summary["average"] is not None
                    else None
                ),
                "sample_count": (
                    int(summary["sample_count"] or 0) if summary is not None else 0
                ),
            }
        )
        return result

    def mark_node_offline(self, node_id: int) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                UPDATE nodes SET last_status = 'offline', updated_at = ?
                WHERE id = ? AND enabled = 1
                """,
                (_now(), node_id),
            )

    def mark_node_paused(self, node_id: int) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                UPDATE nodes SET last_status = 'paused', updated_at = ?
                WHERE id = ? AND enabled = 0
                """,
                (_now(), node_id),
            )

    def load_history(self, node_id: int, limit: int = 120) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT ts, cpu, memory, gpu, temperature, load_1, rx_rate, tx_rate
                FROM metrics_history
                WHERE node_id = ?
                ORDER BY ts DESC
                LIMIT ?
                """,
                (node_id, limit),
            ).fetchall()
        return [dict(row) for row in reversed(rows)]

    def load_history_range(
        self, node_id: int, minutes: int, max_points: int = 300
    ) -> list[dict[str, Any]]:
        bucket_seconds = max(1, (minutes * 60 + max_points - 1) // max_points)
        since = _now() - minutes * 60
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT
                    CAST(ts / ? AS INTEGER) * ? AS bucket_ts,
                    AVG(cpu) AS cpu,
                    AVG(memory) AS memory,
                    AVG(gpu) AS gpu,
                    AVG(temperature) AS temperature,
                    AVG(load_1) AS load_1,
                    AVG(rx_rate) AS rx_rate,
                    AVG(tx_rate) AS tx_rate
                FROM metrics_history
                WHERE node_id = ? AND ts >= ?
                GROUP BY CAST(ts / ? AS INTEGER)
                ORDER BY bucket_ts
                LIMIT ?
                """,
                (
                    bucket_seconds,
                    bucket_seconds,
                    node_id,
                    since,
                    bucket_seconds,
                    max_points,
                ),
            ).fetchall()
        return [
            {
                ("ts" if key == "bucket_ts" else key): (
                    round(value, 2 if key == "load_1" else 1)
                    if isinstance(value, float)
                    else value
                )
                for key, value in dict(row).items()
            }
            for row in rows
        ]

    def load_network_peak(self, minutes: int) -> dict[str, Any] | None:
        since = _now() - minutes * 60
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT
                    ts,
                    COUNT(*) AS node_count,
                    SUM(COALESCE(rx_rate, 0)) AS rx_rate,
                    SUM(COALESCE(tx_rate, 0)) AS tx_rate,
                    SUM(COALESCE(rx_rate, 0) + COALESCE(tx_rate, 0)) AS total
                FROM metrics_history
                WHERE ts >= ?
                GROUP BY ts
                ORDER BY total DESC, ts DESC
                LIMIT 1
                """,
                (since,),
            ).fetchone()
            if not row:
                return None
            nodes = connection.execute(
                """
                SELECT
                    m.node_id AS id,
                    n.name,
                    n.host,
                    m.rx_rate AS rx,
                    m.tx_rate AS tx,
                    COALESCE(m.rx_rate, 0) + COALESCE(m.tx_rate, 0) AS total
                FROM metrics_history m
                JOIN nodes n ON n.id = m.node_id
                WHERE m.ts = ?
                ORDER BY total DESC, m.node_id
                """,
                (row["ts"],),
            ).fetchall()
        result = {
            key: round(value, 1) if isinstance(value, float) else value
            for key, value in dict(row).items()
        }
        result["nodes"] = [
            {
                key: round(value, 1) if isinstance(value, float) else value
                for key, value in dict(node).items()
            }
            for node in nodes
        ]
        return result

    def load_cluster_network_history(
        self, minutes: int, max_points: int = 300
    ) -> list[dict[str, Any]]:
        bucket_seconds = max(1, (minutes * 60 + max_points - 1) // max_points)
        since = _now() - minutes * 60
        with self.connect() as connection:
            rows = connection.execute(
                """
                WITH samples AS (
                    SELECT
                        ts,
                        COUNT(*) AS node_count,
                        SUM(COALESCE(rx_rate, 0)) AS rx_rate,
                        SUM(COALESCE(tx_rate, 0)) AS tx_rate,
                        SUM(COALESCE(rx_rate, 0) + COALESCE(tx_rate, 0)) AS total
                    FROM metrics_history
                    WHERE ts >= ?
                    GROUP BY ts
                ),
                ranked AS (
                    SELECT
                        *,
                        CAST(ts / ? AS INTEGER) AS bucket_index,
                        ROW_NUMBER() OVER (
                            PARTITION BY CAST(ts / ? AS INTEGER)
                            ORDER BY total DESC, ts DESC
                        ) AS rank_in_bucket
                    FROM samples
                )
                SELECT
                    bucket_index * ? AS bucket_ts,
                    ts AS sample_ts,
                    node_count,
                    rx_rate,
                    tx_rate,
                    total
                FROM ranked
                WHERE rank_in_bucket = 1
                ORDER BY bucket_ts
                LIMIT ?
                """,
                (since, bucket_seconds, bucket_seconds, bucket_seconds, max_points),
            ).fetchall()
            if not rows:
                return []
            sample_timestamps = [int(row["sample_ts"]) for row in rows]
            placeholders = ",".join("?" for _ in sample_timestamps)
            node_rows = connection.execute(
                f"""
                SELECT
                    m.ts AS sample_ts,
                    m.node_id AS id,
                    n.name,
                    n.host,
                    m.rx_rate AS rx,
                    m.tx_rate AS tx,
                    COALESCE(m.rx_rate, 0) + COALESCE(m.tx_rate, 0) AS total
                FROM metrics_history m
                JOIN nodes n ON n.id = m.node_id
                WHERE m.ts IN ({placeholders})
                ORDER BY m.ts, total DESC, m.node_id
                """,
                sample_timestamps,
            ).fetchall()
        nodes_by_timestamp: dict[int, list[dict[str, Any]]] = {}
        for node in node_rows:
            item = {
                key: round(value, 1) if isinstance(value, float) else value
                for key, value in dict(node).items()
                if key != "sample_ts"
            }
            nodes_by_timestamp.setdefault(int(node["sample_ts"]), []).append(item)
        return [
            {
                "ts": int(row["bucket_ts"]),
                "sample_ts": int(row["sample_ts"]),
                "node_count": int(row["node_count"]),
                "rx": round(float(row["rx_rate"] or 0), 1),
                "tx": round(float(row["tx_rate"] or 0), 1),
                "total": round(float(row["total"] or 0), 1),
                "byNode": nodes_by_timestamp.get(int(row["sample_ts"]), []),
            }
            for row in rows
        ]

    def get_aigc_config(self) -> dict[str, Any]:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT endpoint, model, api_key_ciphertext, updated_at
                FROM aigc_config
                WHERE id = 1
                """
            ).fetchone()
        if not row:
            return {
                "endpoint": "",
                "model": "",
                "has_api_key": False,
                "updated_at": 0,
            }
        return {
            "endpoint": str(row["endpoint"] or ""),
            "model": str(row["model"] or ""),
            "has_api_key": bool(row["api_key_ciphertext"]),
            "updated_at": int(row["updated_at"] or 0),
        }

    def get_aigc_api_key(self) -> str:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT api_key_ciphertext
                FROM aigc_config
                WHERE id = 1
                """
            ).fetchone()
        if not row or not row["api_key_ciphertext"]:
            return ""
        return self.credential_cipher.decrypt(row["api_key_ciphertext"])

    def save_aigc_config(
        self,
        endpoint: str,
        model: str,
        api_key: str | None = None,
        clear_key: bool = False,
    ) -> dict[str, Any]:
        with self.connect() as connection:
            existing = connection.execute(
                """
                SELECT endpoint, api_key_ciphertext
                FROM aigc_config
                WHERE id = 1
                """
            ).fetchone()
            ciphertext = str(existing["api_key_ciphertext"] or "") if existing else ""
            if clear_key:
                ciphertext = ""
            elif api_key:
                ciphertext = self.credential_cipher.encrypt(str(api_key).strip())
            elif existing and str(existing["endpoint"] or "") != endpoint:
                ciphertext = ""
            connection.execute(
                """
                INSERT INTO aigc_config(
                    id, endpoint, model, api_key_ciphertext, updated_at
                ) VALUES (1, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    endpoint = excluded.endpoint,
                    model = excluded.model,
                    api_key_ciphertext = excluded.api_key_ciphertext,
                    updated_at = excluded.updated_at
                """,
                (endpoint, model, ciphertext, _now()),
            )
        return self.get_aigc_config()

    def prune_history(self, retention_hours: int) -> int:
        cutoff = _now() - retention_hours * 3600
        with self.connect() as connection:
            cursor = connection.execute(
                "DELETE FROM metrics_history WHERE ts < ?", (cutoff,)
            )
            connection.execute(
                "DELETE FROM model_throughput_history WHERE ts < ?", (cutoff,)
            )
        return int(cursor.rowcount)

    def save_discovery(
        self,
        info: dict[str, Any],
        remote_addr: str,
        ssh_user: str = "",
        ssh_port: int = 22,
        ssh_key_path: str = "",
        ssh_password: str | None = None,
        authenticated: bool = False,
        preserve_password: bool = False,
    ) -> None:
        host = str(remote_addr)
        reported_host = str(info.get("host") or "").strip()
        new_info = dict(info)
        new_info.pop("ssh_password", None)
        new_info["authenticated"] = bool(authenticated)
        if reported_host:
            new_info["reported_host"] = reported_host
        timestamp = _now()
        with self.connect() as connection:
            existing = connection.execute(
                "SELECT * FROM discovered_nodes WHERE host = ?", (host,)
            ).fetchone()
            existing_info = _json_load(existing["info"], {}) if existing else {}
            if authenticated:
                merged_info = {**existing_info, **new_info}
            else:
                merged_info = dict(existing_info)
                merged_info.update(
                    {
                        key: value
                        for key, value in new_info.items()
                        if key in {"authenticated", "ssh_error"}
                    }
                )
                if reported_host:
                    merged_info["reported_host"] = reported_host
            payload = json.dumps(
                merged_info,
                ensure_ascii=False,
                separators=(",", ":"),
            )
            if preserve_password and existing:
                password_ciphertext = existing["ssh_password_ciphertext"] or ""
            else:
                password_ciphertext = self.credential_cipher.encrypt(ssh_password)
            machine_id = (
                merged_info.get("machine_id")
                if authenticated
                else (existing["machine_id"] if existing else None)
            )
            name = (
                merged_info.get("hostname") or host
                if authenticated
                else (existing["name"] if existing and existing["name"] else host)
            )
            connection.execute(
                """
                INSERT INTO discovered_nodes(
                    host, machine_id, name, ssh_port, ssh_user, ssh_key_path,
                    ssh_password_ciphertext, info, first_seen, last_seen
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(host) DO UPDATE SET
                    machine_id = excluded.machine_id,
                    name = excluded.name,
                    ssh_port = excluded.ssh_port,
                    ssh_user = excluded.ssh_user,
                    ssh_key_path = excluded.ssh_key_path,
                    ssh_password_ciphertext = excluded.ssh_password_ciphertext,
                    info = excluded.info,
                    last_seen = excluded.last_seen
                """,
                (
                    host,
                    machine_id,
                    name,
                    ssh_port,
                    ssh_user,
                    ssh_key_path,
                    password_ciphertext,
                    payload,
                    timestamp,
                    timestamp,
                ),
            )

    def list_discovered(self, max_age_seconds: int = 900) -> list[dict[str, Any]]:
        cutoff = _now() - max_age_seconds
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT d.*, n.id AS managed_node_id
                FROM discovered_nodes d
                LEFT JOIN nodes n ON n.host = d.host
                WHERE d.last_seen >= ?
                ORDER BY d.name, d.host
                """,
                (cutoff,),
            ).fetchall()
        result = []
        for row in rows:
            item = self._discovered_row(row)
            item["info"] = _json_load(item.get("info"), {})
            item["managed"] = item.pop("managed_node_id") is not None
            result.append(item)
        return result

    def get_discovered_credentials(self, host: str) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM discovered_nodes WHERE host = ?", (host,)
            ).fetchone()
        if not row:
            return None
        item = dict(row)
        item["ssh_password"] = self.credential_cipher.decrypt(
            item.pop("ssh_password_ciphertext", "")
        )
        item["info"] = _json_load(item.get("info"), {})
        return item

    def add_audit(
        self,
        user: dict[str, Any] | None,
        action: str,
        target: str,
        detail: str,
        remote_addr: str,
    ) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO audit_logs(
                    ts, user_id, username, action, target, detail, remote_addr
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _now(),
                    user.get("id") if user else None,
                    user.get("username") if user else None,
                    action,
                    target,
                    detail,
                    remote_addr,
                ),
            )

    def list_audit(self, limit: int = 100) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM audit_logs ORDER BY ts DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(row) for row in rows]

    def create_model_download_task(self, task: dict[str, Any]) -> dict[str, Any]:
        fields = (
            "id",
            "source",
            "repo_id",
            "revision",
            "endpoint",
            "target_host",
            "target_port",
            "target_user",
            "target_path",
            "status",
            "total_bytes",
            "downloaded_bytes",
            "speed_bps",
            "eta_seconds",
            "files_done",
            "files_total",
            "remote_pid",
            "remote_state",
            "remote_log",
            "error",
            "created_by",
            "created_at",
            "started_at",
            "updated_at",
            "finished_at",
        )
        values = [task.get(field) for field in fields]
        placeholders = ",".join("?" for _ in fields)
        with self.connect() as connection:
            connection.execute(
                f"INSERT INTO model_download_tasks({','.join(fields)}) "
                f"VALUES ({placeholders})",
                values,
            )
        return self.get_model_download_task(str(task["id"])) or {}

    def update_model_download_task(
        self, task_id: str, fields: dict[str, Any]
    ) -> dict[str, Any]:
        allowed = {
            "status",
            "total_bytes",
            "downloaded_bytes",
            "speed_bps",
            "eta_seconds",
            "files_done",
            "files_total",
            "remote_pid",
            "remote_state",
            "remote_log",
            "error",
            "started_at",
            "updated_at",
            "finished_at",
        }
        updates = {key: value for key, value in fields.items() if key in allowed}
        if not updates:
            return self.get_model_download_task(task_id) or {}
        updates["updated_at"] = _now()
        assignments = ", ".join(f"{key} = ?" for key in updates)
        with self.connect() as connection:
            connection.execute(
                f"UPDATE model_download_tasks SET {assignments} WHERE id = ?",
                [*updates.values(), task_id],
            )
        return self.get_model_download_task(task_id) or {}

    def get_model_download_task(self, task_id: str) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM model_download_tasks WHERE id = ?", (task_id,)
            ).fetchone()
        return dict(row) if row else None

    def list_model_download_tasks(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM model_download_tasks "
                "ORDER BY created_at DESC LIMIT ?",
                (max(1, min(200, int(limit))),),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_settings(self) -> dict[str, Any]:
        with self.connect() as connection:
            rows = connection.execute("SELECT key, value FROM settings").fetchall()
        return {row["key"]: _json_load(row["value"], row["value"]) for row in rows}

    def update_settings(self, values: dict[str, Any]) -> dict[str, Any]:
        with self.connect() as connection:
            for key, value in values.items():
                connection.execute(
                    """
                    INSERT INTO settings(key, value) VALUES (?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (key, json.dumps(value, ensure_ascii=False)),
                )
        return self.get_settings()

    @staticmethod
    def _node_row(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        password_ciphertext = item.pop("ssh_password_ciphertext", "")
        item["ssh_password_configured"] = bool(password_ciphertext)
        item["tags"] = _json_load(item.get("tags"), [])
        item["latest_metrics"] = _json_load(item.get("latest_metrics"), None)
        item["enabled"] = bool(item.get("enabled"))
        return item

    @staticmethod
    def _discovered_row(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        password_ciphertext = item.pop("ssh_password_ciphertext", "")
        item["ssh_password_configured"] = bool(password_ciphertext)
        return item
