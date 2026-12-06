"""Public service facade for gust tombstone registry and segment eviction compaction."""

from __future__ import annotations

from wind_turbine_index.blade_inverted_seg.contracts import BladeInvertedSegment
from wind_turbine_index.core import WindRulesetConfig, WindSqliteVault, load_wind_ruleset
from wind_turbine_index.gust_tombstone_mgr.contracts import EvictionOutcome, GustTombstone
from wind_turbine_index.gust_tombstone_mgr.eviction_compactor import (
    derive_gust_evictions,
    purge_evicted_entries,
)
from wind_turbine_index.nacelle_slot_feed.contracts import MarineSlotEvent


class GustTombstoneMgrService:
    """Manages gust-evicted turbine tombstones in SQLite WAL and purges inverted segments."""

    def __init__(
        self,
        vault: WindSqliteVault | None = None,
        ruleset: WindRulesetConfig | None = None,
    ) -> None:
        self._vault = vault
        self._rules = ruleset or load_wind_ruleset()

    def register_evictions(
        self,
        active_by_turbine: dict[str, MarineSlotEvent],
        explicit_revokes: set[str] | frozenset[str] = frozenset(),
        reason_label: str = "GUST_SAFETY_LIMIT",
        epoch_num: int | None = None,
    ) -> list[GustTombstone]:
        entries = derive_gust_evictions(
            active_by_turbine=active_by_turbine,
            max_safe_wind_ms=self._rules.max_safe_wind_ms,
            explicit_revokes=explicit_revokes,
            reason_label=reason_label,
        )
        stamped = [
            GustTombstone(
                turbine_id=e.turbine_id,
                evicted_seq=e.evicted_seq,
                evict_reason=e.evict_reason,
                epoch_num=epoch_num,
            )
            for e in entries
        ]
        if self._vault is not None and stamped:
            self._vault.save_evictions(
                [(t.turbine_id, t.evicted_seq, t.evict_reason, t.epoch_num) for t in stamped]
            )
        return stamped

    def fetch_evictions(self) -> list[GustTombstone]:
        if self._vault is None:
            return []
        return [
            GustTombstone(
                turbine_id=str(row[0]),
                evicted_seq=int(row[1]),
                evict_reason=str(row[2]),
                epoch_num=row[3],
            )
            for row in self._vault.load_evictions()
        ]

    def persist_tombstones(self, tombstones: list[GustTombstone]) -> None:
        """Persist pre-built tombstones (INSERT OR REPLACE keeps retries duplicate-free)."""
        if self._vault is None or not tombstones:
            return
        self._vault.save_evictions(
            [(t.turbine_id, t.evicted_seq, t.evict_reason, t.epoch_num) for t in tombstones]
        )

    def purge_segment(
        self,
        segment: BladeInvertedSegment,
        tombstones: list[GustTombstone] | None = None,
        force_purge: bool = False,
    ) -> tuple[BladeInvertedSegment, EvictionOutcome]:
        active = tombstones if tombstones is not None else self.fetch_evictions()
        return purge_evicted_entries(
            segment=segment,
            tombstones=active,
            trigger_ratio=self._rules.eviction_ratio_trigger,
            force_purge=force_purge,
        )
