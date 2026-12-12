from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from app.config import DATA_DIR, DB_PATH, DEFAULT_PROFILES, DEFAULT_SETTINGS


class Database:
    """Thread-safe SQLite storage for profiles, runtime sessions, jobs, settings, and Compute Units history."""

    def __init__(self, db_path: Path = DB_PATH) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()
        self._seed_defaults()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS profiles (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT 'custom',
                    description TEXT NOT NULL DEFAULT '',
                    gpu_chain_json TEXT NOT NULL,
                    high_mem INTEGER NOT NULL DEFAULT 0,
                    local_proxy_port INTEGER NOT NULL DEFAULT 0,
                    auto_wake_on_traffic INTEGER NOT NULL DEFAULT 1,
                    remote_service_port INTEGER NOT NULL,
                    healthcheck_path TEXT NOT NULL DEFAULT '/',
                    idle_ttl_sec INTEGER NOT NULL DEFAULT 300,
                    max_runtime_sec INTEGER NOT NULL DEFAULT 7200,
                    use_gdrive_cache INTEGER NOT NULL DEFAULT 1,
                    cache_subdirs_json TEXT NOT NULL DEFAULT '[]',
                    archive_env INTEGER NOT NULL DEFAULT 0,
                    bootstrap_script TEXT NOT NULL DEFAULT '',
                    pre_stop_script TEXT NOT NULL DEFAULT '',
                    env_vars_json TEXT NOT NULL DEFAULT '{}',
                    gdrive_models_json TEXT NOT NULL DEFAULT '[]',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS session_history (
                    session_id TEXT PRIMARY KEY,
                    profile_id TEXT NOT NULL,
                    colab_session_name TEXT NOT NULL,
                    gpu_type TEXT NOT NULL,
                    high_mem INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    started_at REAL NOT NULL,
                    ready_at REAL,
                    stopped_at REAL,
                    stop_reason TEXT,
                    balance_start_cu REAL,
                    balance_end_cu REAL,
                    estimated_spent_cu REAL NOT NULL DEFAULT 0.0,
                    requests_served INTEGER NOT NULL DEFAULT 0,
                    mode TEXT NOT NULL DEFAULT 'mock'
                );

                CREATE TABLE IF NOT EXISTS usage_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    recorded_at REAL NOT NULL,
                    balance_cu REAL,
                    burn_rate_cu_per_hr REAL,
                    tier_name TEXT,
                    raw_output TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT 'cli'
                );

                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    profile_id TEXT,
                    gpu_requested TEXT NOT NULL,
                    status TEXT NOT NULL,
                    script_code TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    started_at REAL,
                    finished_at REAL,
                    returncode INTEGER,
                    stdout TEXT NOT NULL DEFAULT '',
                    stderr TEXT NOT NULL DEFAULT '',
                    estimated_spent_cu REAL NOT NULL DEFAULT 0.0
                );

                CREATE TABLE IF NOT EXISTS event_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at REAL NOT NULL,
                    level TEXT NOT NULL,
                    component TEXT NOT NULL,
                    message TEXT NOT NULL
                );
                """
            )
            # Safe schema migration for existing databases
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(profiles)").fetchall()}
            if "gdrive_models_json" not in cols:
                conn.execute("ALTER TABLE profiles ADD COLUMN gdrive_models_json TEXT NOT NULL DEFAULT '[]'")

    def _seed_defaults(self) -> None:
        now = time.time()
        with self._lock, self._connect() as conn:
            for key, val in DEFAULT_SETTINGS.items():
                conn.execute(
                    "INSERT OR IGNORE INTO settings (key, value_json, updated_at) VALUES (?, ?, ?)",
                    (key, json.dumps(val), now),
                )

            existing = conn.execute("SELECT COUNT(*) AS cnt FROM profiles").fetchone()["cnt"]
            if existing == 0:
                for p in DEFAULT_PROFILES:
                    self._upsert_profile_conn(conn, p, now)

    def _upsert_profile_conn(self, conn: sqlite3.Connection, p: dict[str, Any], now: float) -> None:
        conn.execute(
            """
            INSERT INTO profiles (
                id, name, category, description, gpu_chain_json, high_mem,
                local_proxy_port, auto_wake_on_traffic, remote_service_port,
                healthcheck_path, idle_ttl_sec, max_runtime_sec,
                use_gdrive_cache, cache_subdirs_json, archive_env,
                bootstrap_script, pre_stop_script, env_vars_json, gdrive_models_json,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                name=excluded.name,
                category=excluded.category,
                description=excluded.description,
                gpu_chain_json=excluded.gpu_chain_json,
                high_mem=excluded.high_mem,
                local_proxy_port=excluded.local_proxy_port,
                auto_wake_on_traffic=excluded.auto_wake_on_traffic,
                remote_service_port=excluded.remote_service_port,
                healthcheck_path=excluded.healthcheck_path,
                idle_ttl_sec=excluded.idle_ttl_sec,
                max_runtime_sec=excluded.max_runtime_sec,
                use_gdrive_cache=excluded.use_gdrive_cache,
                cache_subdirs_json=excluded.cache_subdirs_json,
                archive_env=excluded.archive_env,
                bootstrap_script=excluded.bootstrap_script,
                pre_stop_script=excluded.pre_stop_script,
                env_vars_json=excluded.env_vars_json,
                gdrive_models_json=excluded.gdrive_models_json,
                updated_at=excluded.updated_at
            """,
            (
                p["id"],
                p["name"],
                p.get("category", "custom"),
                p.get("description", ""),
                json.dumps(p.get("gpu_chain", ["T4"])),
                int(bool(p.get("high_mem", False))),
                int(p.get("local_proxy_port", 0)),
                int(bool(p.get("auto_wake_on_traffic", True))),
                int(p["remote_service_port"]),
                p.get("healthcheck_path", "/"),
                int(p.get("idle_ttl_sec", 300)),
                int(p.get("max_runtime_sec", 7200)),
                int(bool(p.get("use_gdrive_cache", True))),
                json.dumps(p.get("cache_subdirs", [])),
                int(bool(p.get("archive_env", False))),
                p.get("bootstrap_script", ""),
                p.get("pre_stop_script", ""),
                json.dumps(p.get("env_vars", {})),
                json.dumps(p.get("gdrive_models", [])),
                now,
                now,
            ),
        )

    # --- Settings ---
    def get_settings(self) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT key, value_json FROM settings").fetchall()
        result = dict(DEFAULT_SETTINGS)
        for row in rows:
            result[row["key"]] = json.loads(row["value_json"])
        return result

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        now = time.time()
        with self._lock, self._connect() as conn:
            for key, val in patch.items():
                if key in DEFAULT_SETTINGS:
                    conn.execute(
                        """
                        INSERT INTO settings (key, value_json, updated_at)
                        VALUES (?, ?, ?)
                        ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at
                        """,
                        (key, json.dumps(val), now),
                    )
        return self.get_settings()

    # --- Profiles ---
    @staticmethod
    def _row_to_profile(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "name": row["name"],
            "category": row["category"],
            "description": row["description"],
            "gpu_chain": json.loads(row["gpu_chain_json"]),
            "high_mem": bool(row["high_mem"]),
            "local_proxy_port": row["local_proxy_port"],
            "auto_wake_on_traffic": bool(row["auto_wake_on_traffic"]),
            "remote_service_port": row["remote_service_port"],
            "healthcheck_path": row["healthcheck_path"],
            "idle_ttl_sec": row["idle_ttl_sec"],
            "max_runtime_sec": row["max_runtime_sec"],
            "use_gdrive_cache": bool(row["use_gdrive_cache"]),
            "cache_subdirs": json.loads(row["cache_subdirs_json"]),
            "archive_env": bool(row["archive_env"]),
            "bootstrap_script": row["bootstrap_script"],
            "pre_stop_script": row["pre_stop_script"],
            "env_vars": json.loads(row["env_vars_json"]),
            "gdrive_models": json.loads(row["gdrive_models_json"] or "[]"),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def list_profiles(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM profiles ORDER BY created_at ASC").fetchall()
        return [self._row_to_profile(r) for r in rows]

    def get_profile(self, profile_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM profiles WHERE id = ?", (profile_id,)).fetchone()
        return self._row_to_profile(row) if row else None

    def upsert_profile(self, profile: dict[str, Any]) -> dict[str, Any]:
        now = time.time()
        with self._lock, self._connect() as conn:
            self._upsert_profile_conn(conn, profile, now)
        res = self.get_profile(profile["id"])
        assert res is not None
        return res

    def delete_profile(self, profile_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM profiles WHERE id = ?", (profile_id,))
            return cur.rowcount > 0

    # --- Session History ---
    def record_session_start(
        self,
        session_id: str,
        profile_id: str,
        colab_session_name: str,
        gpu_type: str,
        high_mem: bool,
        status: str,
        balance_start_cu: float | None,
        mode: str,
    ) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO session_history (
                    session_id, profile_id, colab_session_name, gpu_type, high_mem,
                    status, started_at, balance_start_cu, mode
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    profile_id,
                    colab_session_name,
                    gpu_type,
                    int(high_mem),
                    status,
                    time.time(),
                    balance_start_cu,
                    mode,
                ),
            )

    def update_session_record(self, session_id: str, **fields: Any) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = list(fields.values()) + [session_id]
        with self._lock, self._connect() as conn:
            conn.execute(f"UPDATE session_history SET {cols} WHERE session_id = ?", vals)

    def list_session_history(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM session_history ORDER BY started_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    def get_spent_cu_since(self, since_ts: float) -> float:
        with self._lock, self._connect() as conn:
            s1 = conn.execute(
                "SELECT COALESCE(SUM(estimated_spent_cu), 0.0) AS total FROM session_history WHERE started_at >= ?",
                (since_ts,),
            ).fetchone()["total"]
            s2 = conn.execute(
                "SELECT COALESCE(SUM(estimated_spent_cu), 0.0) AS total FROM jobs WHERE created_at >= ?",
                (since_ts,),
            ).fetchone()["total"]
        return round(float(s1) + float(s2), 3)

    # --- Usage Snapshots ---
    def add_usage_snapshot(
        self,
        balance_cu: float | None,
        burn_rate_cu_per_hr: float | None,
        tier_name: str | None,
        raw_output: str,
        source: str = "cli",
    ) -> dict[str, Any]:
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO usage_snapshots (recorded_at, balance_cu, burn_rate_cu_per_hr, tier_name, raw_output, source)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (now, balance_cu, burn_rate_cu_per_hr, tier_name, raw_output, source),
            )
            # Keep last 500 snapshots
            conn.execute(
                """
                DELETE FROM usage_snapshots WHERE id NOT IN (
                    SELECT id FROM usage_snapshots ORDER BY recorded_at DESC LIMIT 500
                )
                """
            )
        return self.get_latest_usage() or {}

    def get_latest_usage(self) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM usage_snapshots ORDER BY recorded_at DESC LIMIT 1"
            ).fetchone()
        return dict(row) if row else None

    def list_usage_snapshots(self, limit: int = 60) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM usage_snapshots ORDER BY recorded_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    # --- Jobs ---
    def create_job(self, job_id: str, profile_id: str | None, gpu_requested: str, script_code: str) -> dict[str, Any]:
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO jobs (job_id, profile_id, gpu_requested, status, script_code, created_at)
                VALUES (?, ?, ?, 'QUEUED', ?, ?)
                """,
                (job_id, profile_id, gpu_requested, script_code, now),
            )
        return self.get_job(job_id)  # type: ignore[return-value]

    def update_job(self, job_id: str, **fields: Any) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = list(fields.values()) + [job_id]
        with self._lock, self._connect() as conn:
            conn.execute(f"UPDATE jobs SET {cols} WHERE job_id = ?", vals)

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        return dict(row) if row else None

    def list_jobs(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    # --- Event Logs ---
    def log_event(self, level: str, component: str, message: str) -> None:
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO event_logs (created_at, level, component, message) VALUES (?, ?, ?, ?)",
                (now, level.upper(), component, message),
            )
            conn.execute(
                """
                DELETE FROM event_logs WHERE id NOT IN (
                    SELECT id FROM event_logs ORDER BY id DESC LIMIT 400
                )
                """
            )

    def list_events(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM event_logs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]
