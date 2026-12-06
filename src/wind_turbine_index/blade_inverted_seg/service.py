"""Public service facade for building and querying offshore turbine inverted segments."""

from __future__ import annotations

from wind_turbine_index.blade_inverted_seg.contracts import (
    BladeInvertedSegment,
    TurbineSlotPosting,
    VesselMatchFilter,
)
from wind_turbine_index.blade_inverted_seg.turbine_segment import (
    construct_turbine_segment,
    filter_feasible_turbines,
)
from wind_turbine_index.core import WindRulesetConfig, load_wind_ruleset
from wind_turbine_index.nacelle_slot_feed.contracts import MarineSlotEvent


class BladeInvertedSegService:
    """Maintains snapshot-hash keyed turbine segments with automatic stale-hash eviction."""

    def __init__(self, ruleset: WindRulesetConfig | None = None) -> None:
        self._rules = ruleset or load_wind_ruleset()
        self._seg_cache: dict[tuple[str, str], BladeInvertedSegment] = {}

    def get_or_build(
        self,
        seg_name: str,
        epoch_label: str,
        snapshot_hash: str,
        active_by_turbine: dict[str, MarineSlotEvent],
        evicted_ids: set[str] | frozenset[str] = frozenset(),
    ) -> tuple[BladeInvertedSegment, bool]:
        cache_key = (snapshot_hash, seg_name)
        hit = self._seg_cache.get(cache_key)
        if hit is not None:
            return hit, True

        # Evict segments from prior snapshot hashes
        for stale in [k for k in self._seg_cache if k[0] != snapshot_hash]:
            self._seg_cache.pop(stale, None)

        seg = construct_turbine_segment(
            seg_name=seg_name,
            epoch_label=epoch_label,
            snapshot_hash=snapshot_hash,
            active_by_turbine=active_by_turbine,
            mw_tiers=self._rules.mw_rating_tiers,
            max_safe_wind_ms=self._rules.max_safe_wind_ms,
            evicted_ids=evicted_ids,
        )
        self._seg_cache[cache_key] = seg
        return seg, False

    def search_segment(self, segment: BladeInvertedSegment, flt: VesselMatchFilter) -> list[TurbineSlotPosting]:
        return filter_feasible_turbines(
            segment=segment,
            flt=flt,
            mw_tiers=self._rules.mw_rating_tiers,
            max_safe_wave_m=self._rules.max_safe_wave_m,
        )

    def clear_cache(self) -> int:
        n = len(self._seg_cache)
        self._seg_cache.clear()
        return n
