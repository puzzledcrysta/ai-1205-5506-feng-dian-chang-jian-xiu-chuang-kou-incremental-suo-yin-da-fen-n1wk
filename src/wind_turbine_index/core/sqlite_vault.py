"""SQLite WAL vault, atomic epoch manifest persistence, and wind ruleset loader."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import sqlite3
import tempfile
from pathlib import Path
from typing import Any, Callable, TypeVar

T = TypeVar("T")


class WindVaultException(RuntimeError):
    """Domain exception for offshore wind turbine index operations."""

    def __init__(self, err_code: str, detail: str) -> None:
        super().__init__(f"[{err_code}] {detail}")
        self.err_code = err_code
        self.detail = detail


class EpochCasMismatch(WindVaultException):
    """Raised when optimistic epoch version check fails during snapshot promotion."""


class MarineWindowConflict(WindVaultException):
    """Raised when two active snapshot epochs have overlapping validity windows."""


class ForecastLeakageAlert(WindVaultException):
    """Raised when future wind forecast data violates bulletin observation cutoff."""


@dataclasses.dataclass(frozen=True)
class WindRulesetConfig:
    ruleset_name: str
    mw_rating_tiers: tuple[float, ...]
    max_safe_wave_m: float
    max_safe_wind_ms: float
    softmax_beta: float
    eviction_ratio_trigger: float
    utility_coefficients: dict[str, float]


def load_wind_ruleset(rules_path: str | Path | None = None) -> WindRulesetConfig:
    resolved = rules_path or os.environ.get("WIND_SCHEDULE_RULES")
    if resolved is None:
        resolved = Path(__file__).resolve().parents[3] / "configs" / "wind_schedule_rules.json"
    doc = json.loads(Path(resolved).read_text(encoding="utf-8"))
    return WindRulesetConfig(
        ruleset_name=str(doc["ruleset_name"]),
        mw_rating_tiers=tuple(float(v) for v in doc["mw_rating_tiers"]),
        max_safe_wave_m=float(doc["max_safe_wave_m"]),
        max_safe_wind_ms=float(doc["max_safe_wind_ms"]),
        softmax_beta=float(doc["softmax_beta"]),
        eviction_ratio_trigger=float(doc["eviction_ratio_trigger"]),
        utility_coefficients={str(k): float(v) for k, v in doc["utility_coefficients"].items()},
    )


def hash_canonical_object(obj: Any) -> str:
    encoded = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def write_epoch_manifest_atomic(file_path: str | Path, payload: dict[str, Any]) -> str:
    target = Path(file_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, staging = tempfile.mkstemp(prefix=".epoch_", suffix=".json.part", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(staging, target)
    except Exception:
        if os.path.exists(staging):
            os.unlink(staging)
        raise
    return str(target)


class WindSqliteVault:
    """WAL-enabled SQLite vault storing offshore slot feeds, epochs, revocations, and parity logs."""

    def __init__(self, vault_path: str | Path) -> None:
        self.vault_path = Path(vault_path)
        self.vault_path.parent.mkdir(parents=True, exist_ok=True)
        self._bootstrap_tables()

    def open_connection(self) -> sqlite3.Connection:
        db = sqlite3.connect(str(self.vault_path), isolation_level=None, timeout=12.0)
        db.execute("PRAGMA journal_mode=WAL;")
        db.execute("PRAGMA synchronous=NORMAL;")
        db.execute("PRAGMA busy_timeout=5000;")
        return db

    def run_immediate(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        db = self.open_connection()
        try:
            db.execute("BEGIN IMMEDIATE;")
            outcome = fn(db)
            db.execute("COMMIT;")
            return outcome
        except Exception:
            if db.in_transaction:
                db.execute("ROLLBACK;")
            raise
        finally:
            db.close()

    def run_readonly(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        db = self.open_connection()
        try:
            db.execute("BEGIN;")
            outcome = fn(db)
            db.execute("COMMIT;")
            return outcome
        finally:
            db.close()

    def _bootstrap_tables(self) -> None:
        db = self.open_connection()
        try:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS slot_increments (
                    event_seq INTEGER PRIMARY KEY,
                    turbine_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    forecast_issued_ts INTEGER NOT NULL,
                    payload_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS gust_evictions (
                    turbine_id TEXT PRIMARY KEY,
                    evicted_seq INTEGER NOT NULL,
                    evict_reason TEXT NOT NULL,
                    epoch_num INTEGER
                );
                CREATE TABLE IF NOT EXISTS snapshot_epochs (
                    epoch_num INTEGER PRIMARY KEY AUTOINCREMENT,
                    epoch_label TEXT NOT NULL UNIQUE,
                    snapshot_hash TEXT NOT NULL,
                    valid_from INTEGER NOT NULL,
                    valid_until INTEGER NOT NULL,
                    lifecycle_state TEXT NOT NULL,
                    prior_epoch_num INTEGER,
                    slot_total INTEGER NOT NULL,
                    committed_ts INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS epoch_router_head (
                    head_key TEXT PRIMARY KEY,
                    epoch_num INTEGER NOT NULL,
                    epoch_label TEXT NOT NULL,
                    snapshot_hash TEXT NOT NULL,
                    lock_version INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS revoke_manifests (
                    manifest_id TEXT PRIMARY KEY,
                    source_epoch INTEGER NOT NULL,
                    target_epoch INTEGER NOT NULL,
                    alert_reason TEXT NOT NULL,
                    revoked_turbines_json TEXT NOT NULL,
                    resulting_hash TEXT NOT NULL,
                    issued_ts INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS parity_records (
                    record_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    epoch_num INTEGER NOT NULL,
                    snapshot_hash TEXT NOT NULL,
                    check_kind TEXT NOT NULL,
                    summary_json TEXT NOT NULL,
                    checked_ts INTEGER NOT NULL
                );
                """
            )
        finally:
            db.close()

    def save_slot_rows(self, tuples: list[tuple[int, str, str, int, str]]) -> int:
        def _insert(db: sqlite3.Connection) -> int:
            db.executemany(
                "INSERT OR REPLACE INTO slot_increments "
                "(event_seq, turbine_id, action, forecast_issued_ts, payload_json) VALUES (?, ?, ?, ?, ?)",
                tuples,
            )
            return len(tuples)

        return self.run_immediate(_insert)

    def load_slot_rows(self) -> list[tuple[int, str, str, int, str]]:
        return self.run_readonly(
            lambda db: db.execute(
                "SELECT event_seq, turbine_id, action, forecast_issued_ts, payload_json "
                "FROM slot_increments ORDER BY event_seq ASC"
            ).fetchall()
        )

    def save_evictions(self, entries: list[tuple[str, int, str, int | None]]) -> None:
        self.run_immediate(
            lambda db: db.executemany(
                "INSERT OR REPLACE INTO gust_evictions "
                "(turbine_id, evicted_seq, evict_reason, epoch_num) VALUES (?, ?, ?, ?)",
                entries,
            )
        )

    def load_evictions(self) -> list[tuple[str, int, str, int | None]]:
        return self.run_readonly(
            lambda db: db.execute(
                "SELECT turbine_id, evicted_seq, evict_reason, epoch_num "
                "FROM gust_evictions ORDER BY evicted_seq ASC"
            ).fetchall()
        )

    def fetch_head_pointer(self, head_key: str = "active_marine") -> dict[str, Any] | None:
        def _query(db: sqlite3.Connection) -> dict[str, Any] | None:
            row = db.execute(
                "SELECT head_key, epoch_num, epoch_label, snapshot_hash, lock_version "
                "FROM epoch_router_head WHERE head_key = ?",
                (head_key,),
            ).fetchone()
            if row is None:
                return None
            return {
                "head_key": row[0],
                "epoch_num": int(row[1]),
                "epoch_label": str(row[2]),
                "snapshot_hash": str(row[3]),
                "lock_version": int(row[4]),
            }

        return self.run_readonly(_query)

    def list_epoch_rows(self) -> list[dict[str, Any]]:
        def _query(db: sqlite3.Connection) -> list[dict[str, Any]]:
            rows = db.execute(
                "SELECT epoch_num, epoch_label, snapshot_hash, valid_from, valid_until, "
                "lifecycle_state, prior_epoch_num, slot_total, committed_ts "
                "FROM snapshot_epochs ORDER BY epoch_num ASC"
            ).fetchall()
            return [
                {
                    "epoch_num": int(r[0]),
                    "epoch_label": str(r[1]),
                    "snapshot_hash": str(r[2]),
                    "valid_from": int(r[3]),
                    "valid_until": int(r[4]),
                    "lifecycle_state": str(r[5]),
                    "prior_epoch_num": r[6],
                    "slot_total": int(r[7]),
                    "committed_ts": int(r[8]),
                }
                for r in rows
            ]

        return self.run_readonly(_query)

    def save_revoke_manifest(
        self,
        manifest_id: str,
        source_epoch: int,
        target_epoch: int,
        alert_reason: str,
        revoked_turbines: list[str],
        resulting_hash: str,
        issued_ts: int,
    ) -> None:
        self.run_immediate(
            lambda db: db.execute(
                "INSERT INTO revoke_manifests "
                "(manifest_id, source_epoch, target_epoch, alert_reason, revoked_turbines_json, resulting_hash, issued_ts) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    manifest_id,
                    source_epoch,
                    target_epoch,
                    alert_reason,
                    json.dumps(revoked_turbines, ensure_ascii=False),
                    resulting_hash,
                    issued_ts,
                ),
            )
        )

    def load_revoke_manifests(self) -> list[dict[str, Any]]:
        def _query(db: sqlite3.Connection) -> list[dict[str, Any]]:
            rows = db.execute(
                "SELECT manifest_id, source_epoch, target_epoch, alert_reason, "
                "revoked_turbines_json, resulting_hash, issued_ts "
                "FROM revoke_manifests ORDER BY issued_ts ASC"
            ).fetchall()
            return [
                {
                    "manifest_id": r[0],
                    "source_epoch": int(r[1]),
                    "target_epoch": int(r[2]),
                    "alert_reason": r[3],
                    "revoked_turbines": json.loads(r[4]),
                    "resulting_hash": r[5],
                    "issued_ts": int(r[6]),
                }
                for r in rows
            ]

        return self.run_readonly(_query)

    def write_parity_record(
        self,
        epoch_num: int,
        snapshot_hash: str,
        check_kind: str,
        summary: dict[str, Any],
        checked_ts: int,
    ) -> int:
        def _insert(db: sqlite3.Connection) -> int:
            cur = db.execute(
                "INSERT INTO parity_records (epoch_num, snapshot_hash, check_kind, summary_json, checked_ts) "
                "VALUES (?, ?, ?, ?, ?)",
                (epoch_num, snapshot_hash, check_kind, json.dumps(summary, sort_keys=True, ensure_ascii=False), checked_ts),
            )
            return int(cur.lastrowid)

        return self.run_immediate(_insert)

    def load_parity_records(self) -> list[dict[str, Any]]:
        def _query(db: sqlite3.Connection) -> list[dict[str, Any]]:
            rows = db.execute(
                "SELECT record_id, epoch_num, snapshot_hash, check_kind, summary_json, checked_ts "
                "FROM parity_records ORDER BY record_id ASC"
            ).fetchall()
            return [
                {
                    "record_id": int(r[0]),
                    "epoch_num": int(r[1]),
                    "snapshot_hash": r[2],
                    "check_kind": r[3],
                    "summary": json.loads(r[4]),
                    "checked_ts": int(r[5]),
                }
                for r in rows
            ]

        return self.run_readonly(_query)
