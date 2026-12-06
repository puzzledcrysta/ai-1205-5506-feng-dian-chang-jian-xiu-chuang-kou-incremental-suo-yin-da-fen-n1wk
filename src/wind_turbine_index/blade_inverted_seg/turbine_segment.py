"""Inverted index builder and vessel/wave feasibility filter for offshore turbines."""

from __future__ import annotations

import bisect
from collections import defaultdict

from wind_turbine_index.blade_inverted_seg.contracts import (
    BladeInvertedSegment,
    TurbineSlotPosting,
    VesselMatchFilter,
)
from wind_turbine_index.core import hash_canonical_object
from wind_turbine_index.nacelle_slot_feed.contracts import MarineSlotEvent


def resolve_mw_tier(mw_rating: float, tier_bounds: tuple[float, ...]) -> int:
    if not tier_bounds:
        return 0
    return max(0, bisect.bisect_right(tier_bounds, mw_rating) - 1)


def construct_turbine_segment(
    seg_name: str,
    epoch_label: str,
    snapshot_hash: str,
    active_by_turbine: dict[str, MarineSlotEvent],
    mw_tiers: tuple[float, ...],
    max_safe_wind_ms: float,
    evicted_ids: set[str] | frozenset[str] = frozenset(),
) -> BladeInvertedSegment:
    entries: dict[str, TurbineSlotPosting] = {}
    cluster_idx: dict[str, list[str]] = defaultdict(list)
    tier_idx: dict[int, list[str]] = defaultdict(list)
    cap_idx: dict[str, list[str]] = defaultdict(list)
    total_mw = 0.0

    for tid in sorted(active_by_turbine):
        ev = active_by_turbine[tid]
        if ev.action in {"REVOKE", "GALE_HOLD"} or tid in evicted_ids:
            continue
        if ev.wind_speed_ms > max_safe_wind_ms:
            continue
        tier = resolve_mw_tier(ev.mw_rating, mw_tiers)
        posting = TurbineSlotPosting(
            turbine_id=tid,
            substation_cluster=ev.substation_cluster,
            blade_model=ev.blade_model,
            mw_rating=ev.mw_rating,
            mw_tier=tier,
            required_vessel_draft_m=ev.required_vessel_draft_m,
            wave_limit_m=ev.wave_limit_m,
            wind_speed_ms=ev.wind_speed_ms,
            window_start=ev.window_start,
            window_end=ev.window_end,
            capabilities=ev.capabilities,
            event_seq=ev.event_seq,
        )
        entries[tid] = posting
        total_mw += ev.mw_rating
        cluster_idx[ev.substation_cluster].append(tid)
        tier_idx[tier].append(tid)
        for cap in ev.capabilities:
            cap_idx[cap].append(tid)

    checksum = hash_canonical_object(
        {
            "seg_name": seg_name,
            "epoch_label": epoch_label,
            "snapshot_hash": snapshot_hash,
            "turbines": sorted(entries),
            "evicted": sorted(evicted_ids),
            "aggregate_mw": round(total_mw, 4),
        }
    )
    return BladeInvertedSegment(
        seg_name=seg_name,
        epoch_label=epoch_label,
        snapshot_hash=snapshot_hash,
        entries=entries,
        cluster_postings={k: tuple(sorted(v)) for k, v in cluster_idx.items()},
        mw_tier_postings={k: tuple(sorted(v)) for k, v in tier_idx.items()},
        capability_postings={k: tuple(sorted(v)) for k, v in cap_idx.items()},
        evicted_ids=frozenset(evicted_ids),
        aggregate_mw=round(total_mw, 4),
        segment_checksum=checksum,
    )


def filter_feasible_turbines(
    segment: BladeInvertedSegment,
    flt: VesselMatchFilter,
    mw_tiers: tuple[float, ...],
    max_safe_wave_m: float | None = None,
) -> list[TurbineSlotPosting]:
    cluster_hits = set(segment.cluster_postings.get(flt.substation_cluster.upper(), ()))
    if not cluster_hits:
        return []

    min_tier = resolve_mw_tier(flt.min_mw_rating, mw_tiers)
    tier_hits: set[str] = set()
    for t_idx, tids in segment.mw_tier_postings.items():
        if t_idx >= min_tier:
            tier_hits.update(tids)

    pool = cluster_hits & tier_hits
    for cap in flt.required_capabilities:
        pool &= set(segment.capability_postings.get(cap.lower(), ()))
        if not pool:
            return []

    feasible: list[TurbineSlotPosting] = []
    for tid in sorted(pool):
        if tid in segment.evicted_ids:
            continue
        item = segment.entries.get(tid)
        if item is None:
            continue
        if item.mw_rating < flt.min_mw_rating:
            continue
        if item.required_vessel_draft_m > flt.vessel_max_draft_m:
            continue
        # Global wave safety floor clamps any looser per-turbine limit.
        effective_wave_limit = item.wave_limit_m
        if max_safe_wave_m is not None:
            effective_wave_limit = min(effective_wave_limit, max_safe_wave_m)
        if flt.observed_wave_m > effective_wave_limit:
            continue
        # Half-open offshore window [window_start, window_end)
        if not (item.window_start <= flt.dispatch_ts < item.window_end):
            continue
        feasible.append(item)
    return feasible
