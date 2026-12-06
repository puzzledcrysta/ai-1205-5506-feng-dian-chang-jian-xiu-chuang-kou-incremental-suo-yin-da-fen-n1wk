"""Cross-module invariant verifier for wind turbine slot feed, segment, router, and matcher."""

from __future__ import annotations

from decimal import Decimal

from wind_turbine_index.blade_inverted_seg.contracts import BladeInvertedSegment
from wind_turbine_index.core import hash_canonical_object
from wind_turbine_index.crew_window_matcher.contracts import DispatchMatchOutcome
from wind_turbine_index.nacelle_slot_feed.contracts import MarineSlotEvent
from wind_turbine_index.wind_parity_ledger.contracts import ParityDiscrepancy, WindParityReport


def reconcile_wind_parity(
    active_by_turbine: dict[str, MarineSlotEvent],
    segment: BladeInvertedSegment,
    evicted_turbines: set[str],
    max_safe_wind_ms: float,
    head_pointer: dict | None,
    match_outcomes: list[DispatchMatchOutcome],
    checked_ts: int,
) -> WindParityReport:
    discrepancies: list[ParityDiscrepancy] = []

    expected_online: dict[str, MarineSlotEvent] = {}
    for tid, ev in active_by_turbine.items():
        if ev.action in {"REVOKE", "GALE_HOLD"} or ev.wind_speed_ms > max_safe_wind_ms or tid in evicted_turbines:
            continue
        expected_online[tid] = ev

    for tid in sorted(evicted_turbines):
        if tid in segment.entries:
            discrepancies.append(
                ParityDiscrepancy("EVICTED_TURBINE_STILL_IN_SEGMENT", tid, "evicted turbine remains active")
            )

    for tid, ev in sorted(expected_online.items()):
        entry = segment.entries.get(tid)
        if entry is None:
            discrepancies.append(
                ParityDiscrepancy("ONLINE_TURBINE_MISSING", tid, "expected turbine omitted from segment")
            )
            continue
        if abs(entry.mw_rating - ev.mw_rating) > 1e-6:
            discrepancies.append(
                ParityDiscrepancy("MW_RATING_MISMATCH", tid, f"seg={entry.mw_rating} feed={ev.mw_rating}")
            )

    if head_pointer is not None and head_pointer.get("snapshot_hash") != segment.snapshot_hash:
        discrepancies.append(
            ParityDiscrepancy(
                "ROUTER_SNAPSHOT_HASH_DRIFT",
                "*",
                f"head={head_pointer.get('snapshot_hash')} seg={segment.snapshot_hash}",
            )
        )

    checked_slots = 0
    for outcome in match_outcomes:
        if outcome.snapshot_hash != segment.snapshot_hash:
            discrepancies.append(
                ParityDiscrepancy(
                    "MATCHER_STALE_SNAPSHOT_HASH",
                    outcome.req_id,
                    f"outcome={outcome.snapshot_hash} seg={segment.snapshot_hash}",
                )
            )
        for cand in outcome.candidates:
            checked_slots += 1
            if cand.turbine_id in evicted_turbines:
                discrepancies.append(
                    ParityDiscrepancy(
                        "REVOKED_TURBINE_MATCHED",
                        cand.turbine_id,
                        f"req={outcome.req_id} matched evicted turbine",
                    )
                )

    mw_total = sum(Decimal(str(p.mw_rating)) for p in segment.entries.values())
    r_hash = hash_canonical_object(
        {
            "epoch_label": segment.epoch_label,
            "snapshot_hash": segment.snapshot_hash,
            "discrepancies": len(discrepancies),
            "checked_ts": checked_ts,
        }
    )[:12]
    return WindParityReport(
        report_key=f"WPR-{r_hash}",
        epoch_label=segment.epoch_label,
        snapshot_hash=segment.snapshot_hash,
        consistent=len(discrepancies) == 0,
        online_turbine_count=len(segment.entries),
        evicted_count=len(evicted_turbines),
        aggregate_mw=float(mw_total),
        matched_slots_checked=checked_slots,
        discrepancies=tuple(discrepancies),
        checked_ts=checked_ts,
    )
