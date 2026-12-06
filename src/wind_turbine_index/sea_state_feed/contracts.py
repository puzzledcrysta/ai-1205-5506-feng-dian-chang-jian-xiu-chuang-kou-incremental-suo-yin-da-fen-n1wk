"""Data contracts for late-arriving measured sea state (gust / wave) records."""

from __future__ import annotations

import dataclasses
from typing import Any


@dataclasses.dataclass(frozen=True)
class SeaStateMeasurement:
    """One measured sea-surface gust / wave-height record for a turbine location.

    Unlike forecast slot events, measured records describe the actual sea state and
    may arrive late (``received_ts`` after ``measured_ts``); they are honored
    immediately at the matching entry and during storm revoke adjudication.
    """

    record_id: str
    turbine_id: str
    substation_cluster: str
    measured_ts: int
    received_ts: int
    gust_ms: float
    wave_m: float
    record_seq: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "record_id": self.record_id,
            "turbine_id": self.turbine_id,
            "substation_cluster": self.substation_cluster,
            "measured_ts": self.measured_ts,
            "received_ts": self.received_ts,
            "gust_ms": self.gust_ms,
            "wave_m": self.wave_m,
            "record_seq": self.record_seq,
        }


@dataclasses.dataclass(frozen=True)
class RejectedSeaStateNotice:
    record_id: str
    turbine_id: str
    fault_code: str
    reason: str


@dataclasses.dataclass(frozen=True)
class EvictionBasis:
    """Per-turbine adjudication basis recorded in match notes and revoke manifests."""

    turbine_id: str
    basis_code: str
    detail: str
    evidence_record_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "turbine_id": self.turbine_id,
            "basis_code": self.basis_code,
            "detail": self.detail,
            "evidence_record_id": self.evidence_record_id,
        }


@dataclasses.dataclass(frozen=True)
class SeaStateOverlay:
    """Immutable latest-measurement view consumed by matcher and storm engine."""

    latest_by_turbine: dict[str, SeaStateMeasurement]
    record_count: int
    fingerprint: str

    @staticmethod
    def empty() -> "SeaStateOverlay":
        return SeaStateOverlay(latest_by_turbine={}, record_count=0, fingerprint="sea0:empty")

    def find_block(
        self,
        turbine_id: str,
        wave_limit_m: float,
        max_safe_wind_ms: float,
        max_safe_wave_m: float,
    ) -> EvictionBasis | None:
        """Return the blocking basis when the latest measurement breaches a safety bound."""
        from wind_turbine_index.sea_state_feed.sea_state_watch import assess_measured_block

        measurement = self.latest_by_turbine.get(turbine_id)
        if measurement is None:
            return None
        return assess_measured_block(
            measurement,
            wave_limit_m=wave_limit_m,
            max_safe_wind_ms=max_safe_wind_ms,
            max_safe_wave_m=max_safe_wave_m,
        )


@dataclasses.dataclass(frozen=True)
class SeaStateIngestReport:
    accepted: tuple[SeaStateMeasurement, ...]
    rejected: tuple[RejectedSeaStateNotice, ...]
    duplicate_record_ids: tuple[str, ...]
    overlay_fingerprint: str
