"""SQLite WAL store with optimistic locking, atomic JSON export, and config-hash cache invalidation."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable


class ResinDomainError(Exception):
    """Base domain error with structured error code for CLI and HTTP 400 mapping."""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "error_code": self.code,
            "message": self.message,
            "details": self.details,
        }


class ValidationError(ResinDomainError):
    """Raised when buyer request, telemetry, or flight schema is malformed."""


class StaleVersionError(ResinDomainError):
    """Raised when optimistic version check fails during concurrent publish/rollback."""


class DependencyCycleError(ResinDomainError):
    """Raised when stage/cache dependency graph contains a cycle."""


class StorageFallbackError(ResinDomainError):
    """Raised when storage path cannot be opened and fallback is disallowed."""


def utc_now_iso() -> str:
    """Return current UTC timestamp formatted with trailing Z."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def canonical_config_hash(payload: dict[str, Any]) -> str:
    """Compute deterministic SHA-256 hex digest over sorted canonical JSON."""
    serialized = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


@dataclass
class CacheInvalidationEvent:
    previous_hash: str
    new_hash: str
    version: int
    trigger: str
    invalidated_modules: list[str] = field(default_factory=list)


class ConfigHashRegistry:
    """Tracks canonical config_hash, validates stage DAG acyclicity, and invalidates downstream caches."""

    def __init__(self, initial_hash: str = "init-0000") -> None:
        self._lock = threading.RLock()
        self._current_hash = initial_hash
        self._version = 0
        self._listeners: dict[str, Callable[[str, str, int], None]] = {}
        self._dag_edges: dict[str, list[str]] = {}
        self._history: list[CacheInvalidationEvent] = []

    @property
    def current_hash(self) -> str:
        with self._lock:
            return self._current_hash

    @property
    def current_version(self) -> int:
        with self._lock:
            return self._version

    def register_stage_edges(self, edges: dict[str, list[str]]) -> list[str]:
        """Validate stage dependency graph via non-recursive 3-color DFS and return topological order."""
        nodes = sorted(set(edges.keys()) | {dst for targets in edges.values() for dst in targets})
        color: dict[str, int] = {n: 0 for n in nodes}
        order: list[str] = []

        for start in nodes:
            if color[start] != 0:
                continue
            stack: list[tuple[str, int]] = [(start, 0)]
            path: list[str] = [start]
            color[start] = 1
            while stack:
                node, idx = stack[-1]
                neighbors = sorted(edges.get(node, []))
                if idx < len(neighbors):
                    stack[-1] = (node, idx + 1)
                    nxt = neighbors[idx]
                    if color[nxt] == 1:
                        cycle_start = path.index(nxt) if nxt in path else 0
                        cycle = path[cycle_start:] + [nxt]
                        raise DependencyCycleError(
                            "STAGE_DEPENDENCY_CYCLE",
                            f"Cycle detected in pipeline cache graph: {' -> '.join(cycle)}",
                            {"cycle": cycle},
                        )
                    if color[nxt] == 0:
                        color[nxt] = 1
                        path.append(nxt)
                        stack.append((nxt, 0))
                else:
                    color[node] = 2
                    order.append(node)
                    stack.pop()
                    if path and path[-1] == node:
                        path.pop()

        with self._lock:
            self._dag_edges = {k: list(v) for k, v in edges.items()}
        return list(reversed(order))

    def register_listener(self, module_name: str, callback: Callable[[str, str, int], None]) -> None:
        """Register downstream module cache invalidation listener."""
        with self._lock:
            self._listeners[module_name] = callback

    def propagate(self, new_hash: str, version: int, trigger: str = "publish") -> CacheInvalidationEvent:
        """Broadcast new config_hash to all registered downstream modules."""
        with self._lock:
            prev = self._current_hash
            self._current_hash = new_hash
            self._version = version
            invalidated: list[str] = []
            for mod_name in sorted(self._listeners):
                self._listeners[mod_name](prev, new_hash, version)
                invalidated.append(mod_name)
            event = CacheInvalidationEvent(
                previous_hash=prev,
                new_hash=new_hash,
                version=version,
                trigger=trigger,
                invalidated_modules=invalidated,
            )
            self._history.append(event)
            return event

    def history(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {
                    "previous_hash": ev.previous_hash,
                    "new_hash": ev.new_hash,
                    "version": ev.version,
                    "trigger": ev.trigger,
                    "invalidated_modules": list(ev.invalidated_modules),
                }
                for ev in self._history
            ]


def atomic_write_json(target_path: str | Path, payload: Any) -> dict[str, Any]:
    """Write JSON atomically via NamedTemporaryFile + fsync + os.replace with fallback diagnostics."""
    dest = Path(target_path)
    serialized = json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_fd, tmp_name = tempfile.mkstemp(
            prefix=f".{dest.stem}_",
            suffix=".tmp",
            dir=str(dest.parent),
        )
        try:
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as handle:
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, dest)
        except Exception:
            if os.path.exists(tmp_name):
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
            raise
        return {
            "written": True,
            "fallback_used": False,
            "path": str(dest),
            "bytes": len(serialized.encode("utf-8")),
            "error": None,
        }
    except (OSError, NotADirectoryError, PermissionError) as exc:
        return {
            "written": False,
            "fallback_used": True,
            "path": str(dest),
            "bytes": 0,
            "error": f"{type(exc).__name__}: {exc}",
            "fallback_payload_sha256": hashlib.sha256(serialized.encode("utf-8")).hexdigest(),
        }


class ResinWalStore:
    """Thread-safe SQLite WAL persistence with BEGIN IMMEDIATE optimistic version locking."""

    def __init__(self, db_path: str | Path | None = None, allow_fallback: bool = True) -> None:
        raw_path = str(db_path) if db_path is not None else os.environ.get("RRA_DB_PATH", ":memory:")
        self.requested_path = raw_path
        self.fallback_used = False
        self.fallback_reason: str | None = None
        self._lock = threading.RLock()
        self._conn = self._open_connection(raw_path, allow_fallback)
        self._init_schema()

    def _open_connection(self, raw_path: str, allow_fallback: bool) -> sqlite3.Connection:
        if raw_path == ":memory:":
            conn = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
            conn.row_factory = sqlite3.Row
            return conn
        path = Path(raw_path)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            conn.execute("PRAGMA foreign_keys=ON;")
            return conn
        except (OSError, NotADirectoryError, PermissionError, sqlite3.Error) as exc:
            if not allow_fallback:
                raise StorageFallbackError(
                    "STORAGE_PATH_UNWRITABLE",
                    f"Cannot initialize SQLite WAL at {raw_path}: {exc}",
                    {"requested_path": raw_path},
                ) from exc
            self.fallback_used = True
            self.fallback_reason = f"{type(exc).__name__}: {exc}"
            conn = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
            conn.row_factory = sqlite3.Row
            return conn

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS experiment_namespaces (
                    namespace TEXT PRIMARY KEY,
                    version INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    state TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    updated_utc TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS experiment_revisions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    namespace TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    action TEXT NOT NULL,
                    effective_start_utc TEXT NOT NULL,
                    effective_end_utc TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_utc TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS routing_verdicts (
                    verdict_id TEXT PRIMARY KEY,
                    request_id TEXT NOT NULL,
                    buyer_id TEXT NOT NULL,
                    polymer_family TEXT NOT NULL,
                    bucket_id INTEGER NOT NULL,
                    winning_experiment_id TEXT,
                    winning_variant_id TEXT,
                    winning_layer_type TEXT,
                    config_hash TEXT NOT NULL,
                    decision_status TEXT NOT NULL,
                    conflicts_json TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_utc TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS rollback_vouchers (
                    voucher_id TEXT PRIMARY KEY,
                    experiment_id TEXT NOT NULL,
                    namespace TEXT NOT NULL,
                    previous_version INTEGER NOT NULL,
                    new_version INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    trigger_reason TEXT NOT NULL,
                    fallback_arm TEXT NOT NULL,
                    metrics_json TEXT NOT NULL,
                    issued_utc TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS breaker_states (
                    experiment_id TEXT PRIMARY KEY,
                    state TEXT NOT NULL,
                    breach_streak INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    last_p_value REAL NOT NULL,
                    last_return_rate REAL NOT NULL,
                    updated_utc TEXT NOT NULL
                );
                """
            )

    def get_namespace(self, namespace: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT namespace, version, config_hash, state, payload_json, updated_utc "
                "FROM experiment_namespaces WHERE namespace = ?",
                (namespace,),
            ).fetchone()
            if row is None:
                return None
            return {
                "namespace": row["namespace"],
                "version": int(row["version"]),
                "config_hash": row["config_hash"],
                "state": row["state"],
                "payload": json.loads(row["payload_json"]),
                "updated_utc": row["updated_utc"],
            }

    def publish_namespace_optimistic(
        self,
        namespace: str,
        expected_version: int,
        state: str,
        payload: dict[str, Any],
        config_hash: str,
        action: str,
        effective_start_utc: str,
        effective_end_utc: str,
    ) -> dict[str, Any]:
        """Atomically increment namespace version inside BEGIN IMMEDIATE or raise StaleVersionError."""
        now = utc_now_iso()
        payload_json = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                row = self._conn.execute(
                    "SELECT version, config_hash FROM experiment_namespaces WHERE namespace = ?",
                    (namespace,),
                ).fetchone()
                current_version = int(row["version"]) if row is not None else 0
                if current_version != expected_version:
                    self._conn.execute("ROLLBACK;")
                    raise StaleVersionError(
                        "STALE_VERSION_CONFLICT",
                        f"Expected version {expected_version} for namespace '{namespace}', "
                        f"but current version is {current_version}.",
                        {
                            "namespace": namespace,
                            "expected_version": expected_version,
                            "current_version": current_version,
                        },
                    )
                new_version = current_version + 1
                if row is None:
                    self._conn.execute(
                        """
                        INSERT INTO experiment_namespaces
                        (namespace, version, config_hash, state, payload_json, updated_utc)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (namespace, new_version, config_hash, state, payload_json, now),
                    )
                else:
                    self._conn.execute(
                        """
                        UPDATE experiment_namespaces
                        SET version = ?, config_hash = ?, state = ?, payload_json = ?, updated_utc = ?
                        WHERE namespace = ?
                        """,
                        (new_version, config_hash, state, payload_json, now, namespace),
                    )
                self._conn.execute(
                    """
                    INSERT INTO experiment_revisions
                    (namespace, version, config_hash, action, effective_start_utc, effective_end_utc, payload_json, created_utc)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (namespace, new_version, config_hash, action, effective_start_utc, effective_end_utc, payload_json, now),
                )
                self._conn.execute("COMMIT;")
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK;")
                raise
        return {
            "namespace": namespace,
            "previous_version": expected_version,
            "version": new_version,
            "config_hash": config_hash,
            "state": state,
            "action": action,
            "updated_utc": now,
        }

    def list_revisions(self, namespace: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT version, config_hash, action, effective_start_utc, effective_end_utc, payload_json, created_utc
                FROM experiment_revisions WHERE namespace = ? ORDER BY version ASC
                """,
                (namespace,),
            ).fetchall()
            return [
                {
                    "version": int(r["version"]),
                    "config_hash": r["config_hash"],
                    "action": r["action"],
                    "effective_start_utc": r["effective_start_utc"],
                    "effective_end_utc": r["effective_end_utc"],
                    "payload": json.loads(r["payload_json"]),
                    "created_utc": r["created_utc"],
                }
                for r in rows
            ]

    def save_routing_verdict(self, record: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO routing_verdicts
                    (verdict_id, request_id, buyer_id, polymer_family, bucket_id,
                     winning_experiment_id, winning_variant_id, winning_layer_type,
                     config_hash, decision_status, conflicts_json, payload_json, created_utc)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record["verdict_id"],
                        record["request_id"],
                        record["buyer_id"],
                        record["polymer_family"],
                        int(record["bucket_id"]),
                        record.get("winning_experiment_id"),
                        record.get("winning_variant_id"),
                        record.get("winning_layer_type"),
                        record["config_hash"],
                        record["decision_status"],
                        json.dumps(record.get("conflicts", []), ensure_ascii=False),
                        json.dumps(record, ensure_ascii=False, sort_keys=True),
                        record.get("created_utc", utc_now_iso()),
                    ),
                )
                self._conn.execute("COMMIT;")
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK;")
                raise

    def save_rollback_voucher(self, voucher: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO rollback_vouchers
                    (voucher_id, experiment_id, namespace, previous_version, new_version,
                     config_hash, trigger_reason, fallback_arm, metrics_json, issued_utc)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        voucher["voucher_id"],
                        voucher["experiment_id"],
                        voucher["namespace"],
                        int(voucher["previous_version"]),
                        int(voucher["new_version"]),
                        voucher["config_hash"],
                        voucher["trigger_reason"],
                        voucher["fallback_arm"],
                        json.dumps(voucher.get("metrics", {}), ensure_ascii=False, sort_keys=True),
                        voucher.get("issued_utc", utc_now_iso()),
                    ),
                )
                self._conn.execute("COMMIT;")
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK;")
                raise

    def upsert_breaker_state(self, state_record: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO breaker_states
                    (experiment_id, state, breach_streak, config_hash, last_p_value, last_return_rate, updated_utc)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        state_record["experiment_id"],
                        state_record["state"],
                        int(state_record["breach_streak"]),
                        state_record["config_hash"],
                        float(state_record["last_p_value"]),
                        float(state_record["last_return_rate"]),
                        state_record.get("updated_utc", utc_now_iso()),
                    ),
                )
                self._conn.execute("COMMIT;")
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK;")
                raise

    def query_verdicts(self, limit: int = 50, config_hash: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if config_hash:
                rows = self._conn.execute(
                    "SELECT payload_json FROM routing_verdicts WHERE config_hash = ? ORDER BY created_utc DESC, verdict_id DESC LIMIT ?",
                    (config_hash, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT payload_json FROM routing_verdicts ORDER BY created_utc DESC, verdict_id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [json.loads(r["payload_json"]) for r in rows]

    def query_vouchers(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT voucher_id, experiment_id, namespace, previous_version, new_version,
                       config_hash, trigger_reason, fallback_arm, metrics_json, issued_utc
                FROM rollback_vouchers ORDER BY issued_utc DESC, voucher_id DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [
                {
                    "voucher_id": r["voucher_id"],
                    "experiment_id": r["experiment_id"],
                    "namespace": r["namespace"],
                    "previous_version": int(r["previous_version"]),
                    "new_version": int(r["new_version"]),
                    "config_hash": r["config_hash"],
                    "trigger_reason": r["trigger_reason"],
                    "fallback_arm": r["fallback_arm"],
                    "metrics": json.loads(r["metrics_json"]),
                    "issued_utc": r["issued_utc"],
                }
                for r in rows
            ]

    def close(self) -> None:
        with self._lock:
            self._conn.close()
