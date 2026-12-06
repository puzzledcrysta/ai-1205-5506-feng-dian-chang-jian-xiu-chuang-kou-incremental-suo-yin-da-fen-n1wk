"""Atomic epoch promotion, marine validity interval verification, and CAS pointer logic."""

from __future__ import annotations

import sqlite3
from typing import Any

from wind_turbine_index.core import (
    EpochCasMismatch,
    MarineWindowConflict,
    WindSqliteVault,
    hash_canonical_object,
)
from wind_turbine_index.wind_snapshot_router.contracts import SnapshotEpochMeta


def compute_snapshot_hash(
    epoch_label: str,
    ruleset_name: str,
    segment_checksum: str,
    evicted_turbines: tuple[str, ...],
    extra: dict[str, Any] | None = None,
) -> str:
    return hash_canonical_object(
        {
            "epoch_label": epoch_label,
            "ruleset_name": ruleset_name,
            "segment_checksum": segment_checksum,
            "evicted_turbines": sorted(evicted_turbines),
            "extra": extra or {},
        }
    )


def has_validity_overlap(start_x: int, end_x: int, start_y: int, end_y: int) -> bool:
    return start_x < end_y and start_y < end_x


def promote_epoch_atomic(
    vault: WindSqliteVault,
    epoch_label: str,
    snapshot_hash: str,
    valid_from: int,
    valid_until: int,
    slot_total: int,
    committed_ts: int,
    expected_lock_version: int | None = None,
    head_key: str = "active_marine",
) -> tuple[SnapshotEpochMeta, int | None, int]:
    if valid_from >= valid_until:
        raise MarineWindowConflict(
            "INVALID_EPOCH_SPAN",
            f"valid_from={valid_from} >= valid_until={valid_until}",
        )

    def _tx_body(db: sqlite3.Connection) -> tuple[SnapshotEpochMeta, int | None, int]:
        head = db.execute(
            "SELECT epoch_num, lock_version FROM epoch_router_head WHERE head_key = ?",
            (head_key,),
        ).fetchone()
        cur_lock = int(head[1]) if head is not None else 0
        prior_epoch = int(head[0]) if head is not None else None

        if expected_lock_version is not None and expected_lock_version != cur_lock:
            raise EpochCasMismatch(
                "STALE_EPOCH_LOCK",
                f"expected lock_version={expected_lock_version}, actual={cur_lock}",
            )

        existing_actives = db.execute(
            "SELECT epoch_num, epoch_label, valid_from, valid_until "
            "FROM snapshot_epochs WHERE lifecycle_state = 'ONLINE'"
        ).fetchall()
        for row in existing_actives:
            row_id = int(row[0])
            if row_id == prior_epoch:
                continue
            if has_validity_overlap(valid_from, valid_until, int(row[2]), int(row[3])):
                raise MarineWindowConflict(
                    "EPOCH_WINDOW_COLLISION",
                    f"[{valid_from}, {valid_until}) collides with {row[1]} [{row[2]}, {row[3]})",
                )

        if prior_epoch is not None:
            prior_row = db.execute(
                "SELECT epoch_label, valid_from, valid_until FROM snapshot_epochs WHERE epoch_num = ?",
                (prior_epoch,),
            ).fetchone()
            if prior_row is not None and has_validity_overlap(
                valid_from, valid_until, int(prior_row[1]), int(prior_row[2])
            ):
                if int(prior_row[1]) < valid_from:
                    db.execute(
                        "UPDATE snapshot_epochs SET valid_until = ?, lifecycle_state = 'RETIRED' WHERE epoch_num = ?",
                        (valid_from, prior_epoch),
                    )
                else:
                    raise MarineWindowConflict(
                        "EPOCH_WINDOW_COLLISION",
                        f"[{valid_from}, {valid_until}) overlaps active {prior_row[0]} [{prior_row[1]}, {prior_row[2]})",
                    )
            else:
                db.execute(
                    "UPDATE snapshot_epochs SET lifecycle_state = 'RETIRED' WHERE epoch_num = ?",
                    (prior_epoch,),
                )

        try:
            cur = db.execute(
                "INSERT INTO snapshot_epochs "
                "(epoch_label, snapshot_hash, valid_from, valid_until, lifecycle_state, prior_epoch_num, slot_total, committed_ts) "
                "VALUES (?, ?, ?, ?, 'ONLINE', ?, ?, ?)",
                (epoch_label, snapshot_hash, valid_from, valid_until, prior_epoch, slot_total, committed_ts),
            )
        except sqlite3.IntegrityError as exc:
            raise EpochCasMismatch("DUPLICATE_EPOCH_LABEL", f"epoch_label={epoch_label} already exists") from exc

        new_epoch_num = int(cur.lastrowid)
        next_lock = cur_lock + 1
        db.execute(
            "INSERT INTO epoch_router_head (head_key, epoch_num, epoch_label, snapshot_hash, lock_version) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(head_key) DO UPDATE SET "
            "epoch_num=excluded.epoch_num, epoch_label=excluded.epoch_label, "
            "snapshot_hash=excluded.snapshot_hash, lock_version=excluded.lock_version",
            (head_key, new_epoch_num, epoch_label, snapshot_hash, next_lock),
        )
        meta = SnapshotEpochMeta(
            epoch_num=new_epoch_num,
            epoch_label=epoch_label,
            snapshot_hash=snapshot_hash,
            valid_from=valid_from,
            valid_until=valid_until,
            lifecycle_state="ONLINE",
            prior_epoch_num=prior_epoch,
            slot_total=slot_total,
            committed_ts=committed_ts,
        )
        return meta, prior_epoch, next_lock

    return vault.run_immediate(_tx_body)


def repoint_epoch_cas(
    vault: WindSqliteVault,
    target_epoch_num: int,
    expected_lock_version: int,
    head_key: str = "active_marine",
) -> tuple[SnapshotEpochMeta, int, int]:
    def _tx_body(db: sqlite3.Connection) -> tuple[SnapshotEpochMeta, int, int]:
        head = db.execute(
            "SELECT epoch_num, lock_version FROM epoch_router_head WHERE head_key = ?",
            (head_key,),
        ).fetchone()
        if head is None:
            raise EpochCasMismatch("EMPTY_ROUTER_HEAD", "no active epoch pointer")
        old_epoch = int(head[0])
        cur_lock = int(head[1])
        if expected_lock_version != cur_lock:
            raise EpochCasMismatch(
                "STALE_EPOCH_LOCK",
                f"expected lock_version={expected_lock_version}, actual={cur_lock}",
            )
        target = db.execute(
            "SELECT epoch_num, epoch_label, snapshot_hash, valid_from, valid_until, "
            "lifecycle_state, prior_epoch_num, slot_total, committed_ts "
            "FROM snapshot_epochs WHERE epoch_num = ?",
            (target_epoch_num,),
        ).fetchone()
        if target is None:
            raise EpochCasMismatch("MISSING_TARGET_EPOCH", f"epoch_num={target_epoch_num} missing")

        db.execute("UPDATE snapshot_epochs SET lifecycle_state = 'REVOKED' WHERE epoch_num = ?", (old_epoch,))
        db.execute("UPDATE snapshot_epochs SET lifecycle_state = 'ONLINE' WHERE epoch_num = ?", (target_epoch_num,))
        next_lock = cur_lock + 1
        db.execute(
            "UPDATE epoch_router_head SET epoch_num = ?, epoch_label = ?, snapshot_hash = ?, lock_version = ? "
            "WHERE head_key = ?",
            (target_epoch_num, str(target[1]), str(target[2]), next_lock, head_key),
        )
        meta = SnapshotEpochMeta(
            epoch_num=int(target[0]),
            epoch_label=str(target[1]),
            snapshot_hash=str(target[2]),
            valid_from=int(target[3]),
            valid_until=int(target[4]),
            lifecycle_state="ONLINE",
            prior_epoch_num=target[6],
            slot_total=int(target[7]),
            committed_ts=int(target[8]),
        )
        return meta, old_epoch, next_lock

    return vault.run_immediate(_tx_body)
