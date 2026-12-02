"""SQLite telemetry history, state timeline, and alert/event log store.

Uses SQLite WAL mode with automatic 30-day retention pruning and 1-minute
bucketed rollups for fast dashboard chart queries.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from k10ctl.telemetry import FullStatus

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;

CREATE TABLE IF NOT EXISTS telemetry_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    ip TEXT NOT NULL,
    reachable INTEGER NOT NULL,
    state TEXT NOT NULL,
    process_raw TEXT NOT NULL,
    algo TEXT NOT NULL,
    hashrate REAL,
    board_avg_temp REAL,
    max_board_temp REAL,
    max_chip_temp REAL,
    max_psu_temp REAL,
    fan1 INTEGER,
    fan2 INTEGER,
    avg_voltage REAL,
    total_current REAL,
    est_power_w REAL,
    hash_error INTEGER,
    uptime INTEGER,
    error_text TEXT,
    snapshot_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_samples_ip_ts ON telemetry_samples (ip, ts);
CREATE INDEX IF NOT EXISTS idx_samples_ts ON telemetry_samples (ts);

CREATE TABLE IF NOT EXISTS state_transitions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    ip TEXT NOT NULL,
    from_state TEXT NOT NULL,
    to_state TEXT NOT NULL,
    process_raw TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_states_ip_ts ON state_transitions (ip, ts);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    ip TEXT NOT NULL,
    severity TEXT NOT NULL,
    category TEXT NOT NULL,
    message TEXT NOT NULL,
    acknowledged INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_events_ts ON events (ts);
"""


class TelemetryStore:
    """Thread-safe SQLite store for K10 telemetry, state transitions, and alerts."""

    def __init__(self, db_path: Path | str, retention_days: int = 30) -> None:
        self.db_path = Path(db_path).expanduser()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.retention_days = retention_days
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(SCHEMA_SQL)
            self._conn.commit()
        self._last_states: dict[str, str] = {}
        self._load_last_states()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _load_last_states(self) -> None:
        with self._lock:
            cur = self._conn.execute(
                """
                SELECT s.ip, s.state
                FROM telemetry_samples s
                INNER JOIN (
                    SELECT ip, MAX(ts) AS max_ts FROM telemetry_samples GROUP BY ip
                ) latest ON s.ip = latest.ip AND s.ts = latest.max_ts
                """
            )
            for row in cur.fetchall():
                self._last_states[str(row["ip"])] = str(row["state"])

    def record_status(self, status: FullStatus, *, ts: float | None = None) -> None:
        now = time.time() if ts is None else ts
        mgr = status.manager
        state = mgr.state.value if (status.reachable and mgr) else "offline"
        process_raw = mgr.process if (status.reachable and mgr) else "offline"
        algo = mgr.algo if mgr else ""
        hashrate = mgr.hashrate_miner if mgr else None
        board_avg = mgr.board_avg_temp if mgr else None
        max_board = mgr.max_board_temp if mgr else None
        max_chip = mgr.max_chip_temp if mgr else None
        max_psu = mgr.max_psu_temp if mgr else None
        fan1 = mgr.fans[0] if (mgr and len(mgr.fans) >= 1) else None
        fan2 = mgr.fans[1] if (mgr and len(mgr.fans) >= 2) else None
        avg_v = mgr.avg_voltage if mgr else None
        total_i = mgr.total_current if mgr else None
        est_w = mgr.estimated_power_watts if mgr else None
        hash_err = mgr.hash_error if mgr else None
        uptime = mgr.system_uptime if mgr else None
        err_text = mgr.error if mgr else status.error
        snap_json = json.dumps(status.to_dict(), ensure_ascii=False)

        with self._lock:
            self._conn.execute(
                """
                INSERT INTO telemetry_samples (
                    ts, ip, reachable, state, process_raw, algo, hashrate,
                    board_avg_temp, max_board_temp, max_chip_temp, max_psu_temp,
                    fan1, fan2, avg_voltage, total_current, est_power_w,
                    hash_error, uptime, error_text, snapshot_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now,
                    status.ip,
                    1 if status.reachable else 0,
                    state,
                    process_raw,
                    algo,
                    hashrate,
                    board_avg,
                    max_board,
                    max_chip,
                    max_psu,
                    fan1,
                    fan2,
                    avg_v,
                    total_i,
                    est_w,
                    hash_err,
                    uptime,
                    err_text,
                    snap_json,
                ),
            )
            prev_state = self._last_states.get(status.ip)
            if prev_state != state:
                self._conn.execute(
                    """
                    INSERT INTO state_transitions (ts, ip, from_state, to_state, process_raw, reason)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        now,
                        status.ip,
                        prev_state or "none",
                        state,
                        process_raw,
                        (mgr.miner_exit_reason if mgr else status.error) or "",
                    ),
                )
                self._last_states[status.ip] = state
            self._conn.commit()

    def record_event(
        self,
        ip: str,
        severity: str,
        category: str,
        message: str,
        *,
        ts: float | None = None,
    ) -> None:
        now = time.time() if ts is None else ts
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO events (ts, ip, severity, category, message)
                VALUES (?, ?, ?, ?, ?)
                """,
                (now, ip, severity, category, message),
            )
            self._conn.commit()

    def prune_old(self, *, now: float | None = None) -> int:
        cutoff = (time.time() if now is None else now) - (self.retention_days * 86400)
        with self._lock:
            c1 = self._conn.execute("DELETE FROM telemetry_samples WHERE ts < ?", (cutoff,)).rowcount
            c2 = self._conn.execute("DELETE FROM state_transitions WHERE ts < ?", (cutoff,)).rowcount
            c3 = self._conn.execute("DELETE FROM events WHERE ts < ?", (cutoff,)).rowcount
            self._conn.commit()
        return (c1 or 0) + (c2 or 0) + (c3 or 0)

    def get_rollup_history(
        self,
        ip: str,
        *,
        since_seconds: int = 86400,
        bucket_seconds: int = 60,
    ) -> list[dict[str, Any]]:
        """Return 1-minute (or N-second) rolled-up series for dashboard charts."""
        since_ts = time.time() - since_seconds
        with self._lock:
            cur = self._conn.execute(
                """
                SELECT
                    CAST(ts / ? AS INTEGER) * ? AS bucket_ts,
                    AVG(hashrate) AS hashrate,
                    AVG(board_avg_temp) AS board_avg_temp,
                    MAX(max_board_temp) AS max_board_temp,
                    MAX(max_chip_temp) AS max_chip_temp,
                    MAX(max_psu_temp) AS max_psu_temp,
                    AVG(fan1) AS fan1,
                    AVG(fan2) AS fan2,
                    AVG(avg_voltage) AS avg_voltage,
                    AVG(total_current) AS total_current,
                    AVG(est_power_w) AS est_power_w,
                    MAX(hash_error) AS hash_error,
                    COUNT(*) AS samples
                FROM telemetry_samples
                WHERE ip = ? AND ts >= ?
                GROUP BY bucket_ts
                ORDER BY bucket_ts ASC
                """,
                (bucket_seconds, bucket_seconds, ip, since_ts),
            )
            return [dict(row) for row in cur.fetchall()]

    def get_state_timeline(self, ip: str, *, since_seconds: int = 86400) -> list[dict[str, Any]]:
        since_ts = time.time() - since_seconds
        with self._lock:
            cur = self._conn.execute(
                """
                SELECT ts, from_state, to_state, process_raw, reason
                FROM state_transitions
                WHERE ip = ? AND ts >= ?
                ORDER BY ts ASC
                """,
                (ip, since_ts),
            )
            return [dict(row) for row in cur.fetchall()]

    def get_events(self, *, ip: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            if ip:
                cur = self._conn.execute(
                    """
                    SELECT id, ts, ip, severity, category, message, acknowledged
                    FROM events WHERE ip = ? ORDER BY ts DESC LIMIT ?
                    """,
                    (ip, limit),
                )
            else:
                cur = self._conn.execute(
                    """
                    SELECT id, ts, ip, severity, category, message, acknowledged
                    FROM events ORDER BY ts DESC LIMIT ?
                    """,
                    (limit,),
                )
            return [dict(row) for row in cur.fetchall()]

    def get_latest_snapshot(self, ip: str) -> dict[str, Any] | None:
        with self._lock:
            cur = self._conn.execute(
                """
                SELECT snapshot_json FROM telemetry_samples
                WHERE ip = ? ORDER BY ts DESC LIMIT 1
                """,
                (ip,),
            )
            row = cur.fetchone()
            if not row or not row["snapshot_json"]:
                return None
            return json.loads(row["snapshot_json"])

    def get_stats(self) -> dict[str, Any]:
        with self._lock:
            samples = self._conn.execute("SELECT COUNT(*) FROM telemetry_samples").fetchone()[0]
            events = self._conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            transitions = self._conn.execute("SELECT COUNT(*) FROM state_transitions").fetchone()[0]
        size_bytes = self.db_path.stat().st_size if self.db_path.exists() else 0
        return {
            "db_path": str(self.db_path),
            "size_bytes": size_bytes,
            "samples": samples,
            "events": events,
            "state_transitions": transitions,
            "retention_days": self.retention_days,
        }
