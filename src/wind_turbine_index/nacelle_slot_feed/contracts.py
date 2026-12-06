"""Data contracts for offshore turbine maintenance window incremental feeds."""

from __future__ import annotations

import dataclasses
from typing import Any


@dataclasses.dataclass(frozen=True)
class MarineSlotEvent:
    event_seq: int
    turbine_id: str
    substation_cluster: str
    blade_model: str
    mw_rating: float
    required_vessel_draft_m: float
    wave_limit_m: float
    wind_speed_ms: float
    window_start: int
    window_end: int
    forecast_issued_ts: int
    action: str
    capabilities: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "event_seq": self.event_seq,
            "turbine_id": self.turbine_id,
            "substation_cluster": self.substation_cluster,
            "blade_model": self.blade_model,
            "mw_rating": self.mw_rating,
            "required_vessel_draft_m": self.required_vessel_draft_m,
            "wave_limit_m": self.wave_limit_m,
            "wind_speed_ms": self.wind_speed_ms,
            "window_start": self.window_start,
            "window_end": self.window_end,
            "forecast_issued_ts": self.forecast_issued_ts,
            "action": self.action,
            "capabilities": list(self.capabilities),
        }


@dataclasses.dataclass(frozen=True)
class RejectedSlotNotice:
    event_seq: int
    turbine_id: str
    fault_code: str
    reason: str


@dataclasses.dataclass(frozen=True)
class FeedIngestionReport:
    bulletin_cutoff_ts: int
    valid_events: tuple[MarineSlotEvent, ...]
    rejected_notices: tuple[RejectedSlotNotice, ...]
    active_by_turbine: dict[str, MarineSlotEvent]
    revoked_turbines: tuple[str, ...]
    feed_fingerprint: str
