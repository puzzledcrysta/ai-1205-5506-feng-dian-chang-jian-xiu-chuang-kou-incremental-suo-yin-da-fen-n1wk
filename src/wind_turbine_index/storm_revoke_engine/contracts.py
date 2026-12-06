"""Data contracts for gale warning revocation commands and rollback manifests."""

from __future__ import annotations

import dataclasses
from typing import Any

from wind_turbine_index.sea_state_feed.contracts import EvictionBasis


@dataclasses.dataclass(frozen=True)
class GaleRevokeCommand:
    alert_id: str
    alert_reason: str
    target_clusters: tuple[str, ...]
    gust_threshold_ms: float
    issued_ts: int
    expected_lock_version: int
    revert_only: bool = False


@dataclasses.dataclass(frozen=True)
class GaleRevokeManifest:
    manifest_id: str
    alert_id: str
    source_epoch: int
    target_epoch: int
    alert_reason: str
    revoked_turbines: tuple[str, ...]
    resulting_hash: str
    lock_version: int
    issued_ts: int
    manifest_file: str | None = None
    revocation_basis: tuple[EvictionBasis, ...] = ()
    sea_state_fingerprint: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "manifest_id": self.manifest_id,
            "alert_id": self.alert_id,
            "source_epoch": self.source_epoch,
            "target_epoch": self.target_epoch,
            "alert_reason": self.alert_reason,
            "revoked_turbines": list(self.revoked_turbines),
            "revocation_basis": [b.as_dict() for b in self.revocation_basis],
            "sea_state_fingerprint": self.sea_state_fingerprint,
            "resulting_hash": self.resulting_hash,
            "lock_version": self.lock_version,
            "issued_ts": self.issued_ts,
            "manifest_file": self.manifest_file,
        }
