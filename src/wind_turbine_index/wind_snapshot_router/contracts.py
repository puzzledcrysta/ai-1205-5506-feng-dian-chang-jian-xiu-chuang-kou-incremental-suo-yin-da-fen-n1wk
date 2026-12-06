"""Contracts for offshore maintenance snapshot epochs and CAS pointer transitions."""

from __future__ import annotations

import dataclasses
from typing import Any


@dataclasses.dataclass(frozen=True)
class SnapshotEpochMeta:
    epoch_num: int
    epoch_label: str
    snapshot_hash: str
    valid_from: int
    valid_until: int
    lifecycle_state: str
    prior_epoch_num: int | None
    slot_total: int
    committed_ts: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "epoch_num": self.epoch_num,
            "epoch_label": self.epoch_label,
            "snapshot_hash": self.snapshot_hash,
            "valid_from": self.valid_from,
            "valid_until": self.valid_until,
            "lifecycle_state": self.lifecycle_state,
            "prior_epoch_num": self.prior_epoch_num,
            "slot_total": self.slot_total,
            "committed_ts": self.committed_ts,
        }


@dataclasses.dataclass(frozen=True)
class EpochPromotionResult:
    epoch: SnapshotEpochMeta
    replaced_epoch_num: int | None
    lock_version: int
    manifest_file: str | None
