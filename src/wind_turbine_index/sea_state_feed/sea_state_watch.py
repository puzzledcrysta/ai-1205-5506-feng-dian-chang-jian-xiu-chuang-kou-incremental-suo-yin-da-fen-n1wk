"""Validation, latest-wins folding, and safety assessment for measured sea state records."""

from __future__ import annotations

from typing import Any, Iterable

from wind_turbine_index.core import hash_canonical_object
from wind_turbine_index.sea_state_feed.contracts import (
    EvictionBasis,
    RejectedSeaStateNotice,
    SeaStateMeasurement,
    SeaStateOverlay,
)


def decode_sea_state_payload(raw: dict[str, Any]) -> SeaStateMeasurement:
    return SeaStateMeasurement(
        record_id=str(raw["record_id"]).strip(),
        turbine_id=str(raw["turbine_id"]).strip().upper(),
        substation_cluster=str(raw["substation_cluster"]).strip().upper(),
        measured_ts=int(raw["measured_ts"]),
        received_ts=int(raw["received_ts"]),
        gust_ms=float(raw["gust_ms"]),
        wave_m=float(raw["wave_m"]),
        record_seq=int(raw.get("record_seq", 0)),
    )


def inspect_sea_state_record(rec: SeaStateMeasurement) -> RejectedSeaStateNotice | None:
    if not rec.record_id or not rec.turbine_id or not rec.substation_cluster:
        return RejectedSeaStateNotice(rec.record_id, rec.turbine_id, "EMPTY_IDENTITY", "missing record/turbine/cluster id")
    if rec.gust_ms < 0.0 or rec.wave_m < 0.0:
        return RejectedSeaStateNotice(
            rec.record_id,
            rec.turbine_id,
            "NEGATIVE_SEA_STATE",
            f"gust_ms={rec.gust_ms}, wave_m={rec.wave_m}",
        )
    if rec.received_ts < rec.measured_ts:
        return RejectedSeaStateNotice(
            rec.record_id,
            rec.turbine_id,
            "NEGATIVE_TRANSIT",
            f"received_ts={rec.received_ts} < measured_ts={rec.measured_ts}",
        )
    return None


def fold_sea_state_records(
    records: list[SeaStateMeasurement],
    known_record_ids: set[str] | frozenset[str] = frozenset(),
) -> tuple[list[SeaStateMeasurement], list[RejectedSeaStateNotice], list[str]]:
    """Validate and dedupe measured records; re-ingesting the same record_id is a no-op."""
    accepted: list[SeaStateMeasurement] = []
    rejected: list[RejectedSeaStateNotice] = []
    duplicates: list[str] = []
    seen: set[str] = set(known_record_ids)

    for rec in sorted(records, key=lambda r: (r.record_seq, r.measured_ts, r.record_id)):
        if rec.record_id in seen:
            duplicates.append(rec.record_id)
            continue
        err = inspect_sea_state_record(rec)
        if err is not None:
            rejected.append(err)
            continue
        seen.add(rec.record_id)
        accepted.append(rec)
    return accepted, rejected, duplicates


def latest_measurements_by_turbine(
    records: Iterable[SeaStateMeasurement],
) -> dict[str, SeaStateMeasurement]:
    """Latest measurement per turbine wins by (measured_ts, record_seq), not arrival order."""
    latest: dict[str, SeaStateMeasurement] = {}
    for rec in records:
        prior = latest.get(rec.turbine_id)
        if prior is None or (rec.measured_ts, rec.record_seq) >= (prior.measured_ts, prior.record_seq):
            latest[rec.turbine_id] = rec
    return latest


def build_overlay(latest_by_turbine: dict[str, SeaStateMeasurement]) -> SeaStateOverlay:
    if not latest_by_turbine:
        return SeaStateOverlay.empty()
    fingerprint = hash_canonical_object(
        {
            "sea_state": [
                [tid, m.record_id, m.measured_ts, m.gust_ms, m.wave_m]
                for tid, m in sorted(latest_by_turbine.items())
            ]
        }
    )
    return SeaStateOverlay(
        latest_by_turbine=dict(latest_by_turbine),
        record_count=len(latest_by_turbine),
        fingerprint=f"sea:{fingerprint[:16]}",
    )


def assess_measured_block(
    measurement: SeaStateMeasurement,
    wave_limit_m: float,
    max_safe_wind_ms: float,
    max_safe_wave_m: float,
) -> EvictionBasis | None:
    """Hard safety verdict of one measured record against global and per-turbine bounds."""
    if measurement.gust_ms > max_safe_wind_ms:
        return EvictionBasis(
            turbine_id=measurement.turbine_id,
            basis_code="MEASURED_GUST_EXCEEDED",
            detail=(
                f"measured_gust_ms={measurement.gust_ms}>max_safe_wind_ms={max_safe_wind_ms} "
                f"rec={measurement.record_id}@{measurement.measured_ts}"
            ),
            evidence_record_id=measurement.record_id,
        )
    if measurement.wave_m > max_safe_wave_m:
        return EvictionBasis(
            turbine_id=measurement.turbine_id,
            basis_code="MEASURED_WAVE_FLOOR_BREACH",
            detail=(
                f"measured_wave_m={measurement.wave_m}>max_safe_wave_m={max_safe_wave_m} "
                f"rec={measurement.record_id}@{measurement.measured_ts}"
            ),
            evidence_record_id=measurement.record_id,
        )
    if measurement.wave_m > wave_limit_m:
        return EvictionBasis(
            turbine_id=measurement.turbine_id,
            basis_code="MEASURED_WAVE_LIMIT_BREACH",
            detail=(
                f"measured_wave_m={measurement.wave_m}>wave_limit_m={wave_limit_m} "
                f"rec={measurement.record_id}@{measurement.measured_ts}"
            ),
            evidence_record_id=measurement.record_id,
        )
    return None
