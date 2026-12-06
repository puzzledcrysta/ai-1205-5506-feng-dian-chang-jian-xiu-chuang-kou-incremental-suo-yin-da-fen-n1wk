"""Target turbine selection under gale alerts and deterministic manifest IDs."""

from __future__ import annotations

from wind_turbine_index.blade_inverted_seg.contracts import BladeInvertedSegment
from wind_turbine_index.core import hash_canonical_object


def select_storm_impacted_turbines(
    segment: BladeInvertedSegment,
    target_clusters: tuple[str, ...],
    gust_threshold_ms: float,
) -> tuple[str, ...]:
    cluster_set = {c.strip().upper() for c in target_clusters if c.strip()}
    impacted = [
        tid
        for tid, post in sorted(segment.entries.items())
        if post.substation_cluster in cluster_set and post.wind_speed_ms >= gust_threshold_ms
    ]
    return tuple(impacted)


def make_manifest_id(alert_id: str, source_epoch: int, target_epoch: int, issued_ts: int) -> str:
    tag = hash_canonical_object(
        {"alert_id": alert_id, "src": source_epoch, "dst": target_epoch, "ts": issued_ts}
    )[:10]
    return f"STORM-{source_epoch}-{target_epoch}-{tag}"
