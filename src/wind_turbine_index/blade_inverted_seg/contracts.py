"""Data contracts for inverted wind turbine segments and vessel match filters."""

from __future__ import annotations

import dataclasses
from typing import Any


@dataclasses.dataclass(frozen=True)
class TurbineSlotPosting:
    turbine_id: str
    substation_cluster: str
    blade_model: str
    mw_rating: float
    mw_tier: int
    required_vessel_draft_m: float
    wave_limit_m: float
    wind_speed_ms: float
    window_start: int
    window_end: int
    capabilities: tuple[str, ...]
    event_seq: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "turbine_id": self.turbine_id,
            "substation_cluster": self.substation_cluster,
            "blade_model": self.blade_model,
            "mw_rating": self.mw_rating,
            "mw_tier": self.mw_tier,
            "required_vessel_draft_m": self.required_vessel_draft_m,
            "wave_limit_m": self.wave_limit_m,
            "wind_speed_ms": self.wind_speed_ms,
            "window_start": self.window_start,
            "window_end": self.window_end,
            "capabilities": list(self.capabilities),
            "event_seq": self.event_seq,
        }


@dataclasses.dataclass(frozen=True)
class BladeInvertedSegment:
    seg_name: str
    epoch_label: str
    snapshot_hash: str
    entries: dict[str, TurbineSlotPosting]
    cluster_postings: dict[str, tuple[str, ...]]
    mw_tier_postings: dict[int, tuple[str, ...]]
    capability_postings: dict[str, tuple[str, ...]]
    evicted_ids: frozenset[str]
    aggregate_mw: float
    segment_checksum: str


@dataclasses.dataclass(frozen=True)
class VesselMatchFilter:
    substation_cluster: str
    min_mw_rating: float
    vessel_max_draft_m: float
    observed_wave_m: float
    dispatch_ts: int
    required_capabilities: tuple[str, ...] = ()
