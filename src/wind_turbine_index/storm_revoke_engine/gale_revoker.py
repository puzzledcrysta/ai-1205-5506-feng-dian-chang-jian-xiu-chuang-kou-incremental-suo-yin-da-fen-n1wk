"""Target turbine selection under gale alerts and deterministic manifest IDs."""

from __future__ import annotations

from wind_turbine_index.blade_inverted_seg.contracts import BladeInvertedSegment
from wind_turbine_index.core import hash_canonical_object
from wind_turbine_index.sea_state_feed.contracts import EvictionBasis, SeaStateOverlay

# Measured sea-surface evidence outranks the stale stored forecast when the
# system adjudicates the sea-sealing eviction scope.
_BASIS_PRIORITY = {
    "MEASURED_GUST_EXCEEDED": 0,
    "MEASURED_WAVE_FLOOR_BREACH": 1,
    "MEASURED_WAVE_LIMIT_BREACH": 2,
    "FORECAST_WIND_EXCEEDED": 3,
}


def adjudicate_revoke_scope(
    segment: BladeInvertedSegment,
    target_clusters: tuple[str, ...],
    gust_threshold_ms: float,
    sea_state: SeaStateOverlay | None = None,
    max_safe_wave_m: float | None = None,
) -> tuple[tuple[str, ...], tuple[EvictionBasis, ...]]:
    """Adjudicate the eviction scope turbine-by-turbine inside the alerted clusters.

    Neither seal-the-whole-cluster (which would wrongly stop sheltered low-wave
    turbines) nor forecast-only per-turbine revocation (which misses sudden
    measured hazards): a turbine is evicted when its stored forecast OR its
    latest measured sea state breaches the alert threshold / safety floor.
    """
    cluster_set = {c.strip().upper() for c in target_clusters if c.strip()}
    impacted: list[str] = []
    bases: list[EvictionBasis] = []
    for tid, post in sorted(segment.entries.items()):
        if post.substation_cluster not in cluster_set:
            continue
        evidence: list[EvictionBasis] = []
        if post.wind_speed_ms >= gust_threshold_ms:
            evidence.append(
                EvictionBasis(
                    turbine_id=tid,
                    basis_code="FORECAST_WIND_EXCEEDED",
                    detail=f"stored_forecast_wind_ms={post.wind_speed_ms}>=gust_threshold_ms={gust_threshold_ms}",
                )
            )
        measurement = sea_state.latest_by_turbine.get(tid) if sea_state is not None else None
        if measurement is not None:
            if measurement.gust_ms >= gust_threshold_ms:
                evidence.append(
                    EvictionBasis(
                        turbine_id=tid,
                        basis_code="MEASURED_GUST_EXCEEDED",
                        detail=(
                            f"measured_gust_ms={measurement.gust_ms}>=gust_threshold_ms={gust_threshold_ms} "
                            f"while stored_forecast_wind_ms={post.wind_speed_ms} not yet updated "
                            f"rec={measurement.record_id}@{measurement.measured_ts}"
                        ),
                        evidence_record_id=measurement.record_id,
                    )
                )
            if max_safe_wave_m is not None and measurement.wave_m > max_safe_wave_m:
                evidence.append(
                    EvictionBasis(
                        turbine_id=tid,
                        basis_code="MEASURED_WAVE_FLOOR_BREACH",
                        detail=(
                            f"measured_wave_m={measurement.wave_m}>max_safe_wave_m={max_safe_wave_m} "
                            f"rec={measurement.record_id}@{measurement.measured_ts}"
                        ),
                        evidence_record_id=measurement.record_id,
                    )
                )
            if measurement.wave_m > post.wave_limit_m:
                evidence.append(
                    EvictionBasis(
                        turbine_id=tid,
                        basis_code="MEASURED_WAVE_LIMIT_BREACH",
                        detail=(
                            f"measured_wave_m={measurement.wave_m}>wave_limit_m={post.wave_limit_m} "
                            f"rec={measurement.record_id}@{measurement.measured_ts}"
                        ),
                        evidence_record_id=measurement.record_id,
                    )
                )
        if not evidence:
            continue
        evidence.sort(key=lambda b: _BASIS_PRIORITY.get(b.basis_code, 9))
        primary = evidence[0]
        impacted.append(tid)
        bases.append(
            EvictionBasis(
                turbine_id=tid,
                basis_code=primary.basis_code,
                detail=" | ".join(e.detail for e in evidence),
                evidence_record_id=primary.evidence_record_id,
            )
        )
    return tuple(impacted), tuple(bases)


def select_storm_impacted_turbines(
    segment: BladeInvertedSegment,
    target_clusters: tuple[str, ...],
    gust_threshold_ms: float,
) -> tuple[str, ...]:
    """Legacy forecast-only selection (kept for backward compatibility)."""
    impacted, _ = adjudicate_revoke_scope(
        segment=segment,
        target_clusters=target_clusters,
        gust_threshold_ms=gust_threshold_ms,
    )
    return impacted


def make_manifest_id(alert_id: str, source_epoch: int, target_epoch: int, issued_ts: int) -> str:
    tag = hash_canonical_object(
        {"alert_id": alert_id, "src": source_epoch, "dst": target_epoch, "ts": issued_ts}
    )[:10]
    return f"STORM-{source_epoch}-{target_epoch}-{tag}"
