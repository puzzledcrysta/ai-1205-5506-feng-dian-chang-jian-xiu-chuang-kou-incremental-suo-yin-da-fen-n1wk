"""Data contracts for offshore crew dispatch requests and matched turbine rankings."""

from __future__ import annotations

import dataclasses
from typing import Any


@dataclasses.dataclass(frozen=True)
class CrewDispatchRequest:
    req_id: str
    substation_cluster: str
    min_mw_rating: float
    vessel_max_draft_m: float
    observed_wave_m: float
    dispatch_ts: int
    required_capabilities: tuple[str, ...] = ()
    expected_turbines: tuple[str, ...] = ()


@dataclasses.dataclass(frozen=True)
class MatchedTurbineSlot:
    turbine_id: str
    blade_model: str
    mw_rating: float
    wave_limit_m: float
    window_start: int
    window_end: int
    utility_score: float
    dispatch_prob: float
    position: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "turbine_id": self.turbine_id,
            "blade_model": self.blade_model,
            "mw_rating": self.mw_rating,
            "wave_limit_m": self.wave_limit_m,
            "window_start": self.window_start,
            "window_end": self.window_end,
            "utility_score": self.utility_score,
            "dispatch_prob": self.dispatch_prob,
            "position": self.position,
        }


@dataclasses.dataclass(frozen=True)
class DispatchMatchOutcome:
    req_id: str
    epoch_label: str
    snapshot_hash: str
    outcome_code: str
    served_from_cache: bool
    candidates: tuple[MatchedTurbineSlot, ...]
    safety_note: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "req_id": self.req_id,
            "epoch_label": self.epoch_label,
            "snapshot_hash": self.snapshot_hash,
            "outcome_code": self.outcome_code,
            "served_from_cache": self.served_from_cache,
            "safety_note": self.safety_note,
            "candidates": [c.as_dict() for c in self.candidates],
        }


@dataclasses.dataclass(frozen=True)
class DispatchEvalSummary:
    recall_at_k: float
    ndcg_at_k: float
    mrr: float
    diag_status: str
    zero_hit_count: int
    scored_count: int
