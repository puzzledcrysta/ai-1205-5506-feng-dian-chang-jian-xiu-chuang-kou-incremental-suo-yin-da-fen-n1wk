"""Data contracts for gust slot tombstones and eviction compaction summaries."""

from __future__ import annotations

import dataclasses


@dataclasses.dataclass(frozen=True)
class GustTombstone:
    turbine_id: str
    evicted_seq: int
    evict_reason: str
    epoch_num: int | None = None


@dataclasses.dataclass(frozen=True)
class EvictionOutcome:
    initial_slots: int
    remaining_slots: int
    evicted_turbines: tuple[str, ...]
    eviction_ratio: float
    purged: bool
    remaining_mw: float
    outcome_hash: str
