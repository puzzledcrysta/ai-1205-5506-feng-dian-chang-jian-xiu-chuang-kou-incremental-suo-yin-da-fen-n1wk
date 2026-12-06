"""Gust eviction identification and tiered inverted-segment tombstone compaction."""

from __future__ import annotations

from wind_turbine_index.blade_inverted_seg.contracts import BladeInvertedSegment, TurbineSlotPosting
from wind_turbine_index.core import hash_canonical_object
from wind_turbine_index.gust_tombstone_mgr.contracts import EvictionOutcome, GustTombstone
from wind_turbine_index.nacelle_slot_feed.contracts import MarineSlotEvent


def derive_gust_evictions(
    active_by_turbine: dict[str, MarineSlotEvent],
    max_safe_wind_ms: float,
    explicit_revokes: set[str] | frozenset[str] = frozenset(),
    reason_label: str = "GUST_SAFETY_LIMIT",
) -> list[GustTombstone]:
    records: dict[str, GustTombstone] = {}
    for tid in sorted(active_by_turbine):
        ev = active_by_turbine[tid]
        if ev.action in {"REVOKE", "GALE_HOLD"}:
            records[tid] = GustTombstone(tid, ev.event_seq, f"FEED_{ev.action}")
        elif ev.wind_speed_ms > max_safe_wind_ms:
            records[tid] = GustTombstone(tid, ev.event_seq, "WIND_SPEED_EXCEEDED")
    for tid in sorted(explicit_revokes):
        seq = active_by_turbine[tid].event_seq if tid in active_by_turbine else 0
        records[tid] = GustTombstone(tid, seq, reason_label)
    return [records[k] for k in sorted(records)]


def purge_evicted_entries(
    segment: BladeInvertedSegment,
    tombstones: list[GustTombstone],
    trigger_ratio: float,
    force_purge: bool = False,
) -> tuple[BladeInvertedSegment, EvictionOutcome]:
    evict_set = {t.turbine_id for t in tombstones}
    initial_n = len(segment.entries)
    dead_hits = sorted(tid for tid in segment.entries if tid in evict_set)
    ratio = (len(dead_hits) / initial_n) if initial_n > 0 else 0.0
    do_purge = force_purge or (len(dead_hits) > 0 and ratio >= trigger_ratio) or len(dead_hits) > 0

    if not do_purge:
        mw_sum = round(sum(p.mw_rating for p in segment.entries.values()), 4)
        digest = hash_canonical_object({"kept": sorted(segment.entries), "evicted": []})
        return segment, EvictionOutcome(
            initial_slots=initial_n,
            remaining_slots=initial_n,
            evicted_turbines=(),
            eviction_ratio=round(ratio, 6),
            purged=False,
            remaining_mw=mw_sum,
            outcome_hash=digest,
        )

    kept_entries: dict[str, TurbineSlotPosting] = {
        tid: post for tid, post in sorted(segment.entries.items()) if tid not in evict_set
    }
    kept_set = set(kept_entries)
    new_clusters = {k: tuple(t for t in v if t in kept_set) for k, v in segment.cluster_postings.items()}
    new_clusters = {k: v for k, v in new_clusters.items() if v}
    new_tiers = {k: tuple(t for t in v if t in kept_set) for k, v in segment.mw_tier_postings.items()}
    new_tiers = {k: v for k, v in new_tiers.items() if v}
    new_caps = {k: tuple(t for t in v if t in kept_set) for k, v in segment.capability_postings.items()}
    new_caps = {k: v for k, v in new_caps.items() if v}

    mw_sum = round(sum(p.mw_rating for p in kept_entries.values()), 4)
    digest = hash_canonical_object({"kept": sorted(kept_entries), "evicted": dead_hits})
    new_seg = BladeInvertedSegment(
        seg_name=f"{segment.seg_name}:purged",
        epoch_label=segment.epoch_label,
        snapshot_hash=segment.snapshot_hash,
        entries=kept_entries,
        cluster_postings=new_clusters,
        mw_tier_postings=new_tiers,
        capability_postings=new_caps,
        evicted_ids=segment.evicted_ids | evict_set,
        aggregate_mw=mw_sum,
        segment_checksum=digest,
    )
    return new_seg, EvictionOutcome(
        initial_slots=initial_n,
        remaining_slots=len(kept_entries),
        evicted_turbines=tuple(dead_hits),
        eviction_ratio=round(ratio, 6),
        purged=True,
        remaining_mw=mw_sum,
        outcome_hash=digest,
    )
