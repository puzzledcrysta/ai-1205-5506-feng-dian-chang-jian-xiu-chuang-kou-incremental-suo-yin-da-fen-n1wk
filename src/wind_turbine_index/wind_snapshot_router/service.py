"""Public service facade for snapshot epoch routing and manifest publishing."""

from __future__ import annotations

from pathlib import Path

from wind_turbine_index.blade_inverted_seg.contracts import BladeInvertedSegment
from wind_turbine_index.core import (
    WindRulesetConfig,
    WindSqliteVault,
    load_wind_ruleset,
    write_epoch_manifest_atomic,
)
from wind_turbine_index.gust_tombstone_mgr.contracts import GustTombstone
from wind_turbine_index.wind_snapshot_router.contracts import EpochPromotionResult, SnapshotEpochMeta
from wind_turbine_index.wind_snapshot_router.epoch_router import (
    compute_snapshot_hash,
    promote_epoch_atomic,
    repoint_epoch_cas,
)


class WindSnapshotRouterService:
    """Routes active offshore maintenance epochs via SQLite WAL CAS and atomic JSON manifests."""

    def __init__(
        self,
        vault: WindSqliteVault,
        ruleset: WindRulesetConfig | None = None,
        epoch_dir: str | Path | None = None,
    ) -> None:
        self._vault = vault
        self._rules = ruleset or load_wind_ruleset()
        self._epoch_dir = Path(epoch_dir) if epoch_dir is not None else None

    def active_head(self) -> dict | None:
        return self._vault.fetch_head_pointer("active_marine")

    def promote_snapshot(
        self,
        epoch_label: str,
        segment: BladeInvertedSegment,
        tombstones: list[GustTombstone],
        valid_from: int,
        valid_until: int,
        committed_ts: int,
        expected_lock_version: int | None = None,
        extra_meta: dict | None = None,
    ) -> EpochPromotionResult:
        evicted_ids = tuple(sorted(t.turbine_id for t in tombstones))
        snap_hash = compute_snapshot_hash(
            epoch_label=epoch_label,
            ruleset_name=self._rules.ruleset_name,
            segment_checksum=segment.segment_checksum,
            evicted_turbines=evicted_ids,
            extra=extra_meta,
        )
        epoch, replaced, lock_ver = promote_epoch_atomic(
            vault=self._vault,
            epoch_label=epoch_label,
            snapshot_hash=snap_hash,
            valid_from=valid_from,
            valid_until=valid_until,
            slot_total=len(segment.entries),
            committed_ts=committed_ts,
            expected_lock_version=expected_lock_version,
        )
        self._vault.write_parity_record(
            epoch_num=epoch.epoch_num,
            snapshot_hash=epoch.snapshot_hash,
            check_kind="EPOCH_PROMOTED",
            summary={
                "epoch_label": epoch_label,
                "replaced_epoch": replaced,
                "lock_version": lock_ver,
                "slot_total": epoch.slot_total,
            },
            checked_ts=committed_ts,
        )
        manifest_file: str | None = None
        if self._epoch_dir is not None:
            manifest_file = write_epoch_manifest_atomic(
                self._epoch_dir / f"epoch_{epoch.epoch_num}_{epoch_label}.json",
                {
                    "epoch": epoch.as_dict(),
                    "lock_version": lock_ver,
                    "entries": {k: v.as_dict() for k, v in sorted(segment.entries.items())},
                    "evicted_ids": list(evicted_ids),
                },
            )
        return EpochPromotionResult(
            epoch=epoch,
            replaced_epoch_num=replaced,
            lock_version=lock_ver,
            manifest_file=manifest_file,
        )

    def rollback_to_epoch(
        self,
        target_epoch_num: int,
        expected_lock_version: int,
        reason: str,
        ts: int,
    ) -> EpochPromotionResult:
        epoch, old_num, lock_ver = repoint_epoch_cas(
            vault=self._vault,
            target_epoch_num=target_epoch_num,
            expected_lock_version=expected_lock_version,
        )
        self._vault.write_parity_record(
            epoch_num=epoch.epoch_num,
            snapshot_hash=epoch.snapshot_hash,
            check_kind="EPOCH_REVERTED",
            summary={"from": old_num, "to": epoch.epoch_num, "reason": reason, "lock_version": lock_ver},
            checked_ts=ts,
        )
        return EpochPromotionResult(
            epoch=epoch,
            replaced_epoch_num=old_num,
            lock_version=lock_ver,
            manifest_file=None,
        )

    def all_epochs(self) -> list[SnapshotEpochMeta]:
        return [
            SnapshotEpochMeta(
                epoch_num=r["epoch_num"],
                epoch_label=r["epoch_label"],
                snapshot_hash=r["snapshot_hash"],
                valid_from=r["valid_from"],
                valid_until=r["valid_until"],
                lifecycle_state=r["lifecycle_state"],
                prior_epoch_num=r["prior_epoch_num"],
                slot_total=r["slot_total"],
                committed_ts=r["committed_ts"],
            )
            for r in self._vault.list_epoch_rows()
        ]
