"""Marine maintenance window validation, half-open boundaries, and forecast anti-leakage."""

from __future__ import annotations

from typing import Any

from wind_turbine_index.core import ForecastLeakageAlert
from wind_turbine_index.nacelle_slot_feed.contracts import MarineSlotEvent, RejectedSlotNotice

ALLOWED_ACTIONS = frozenset({"OPEN", "UPDATE", "REVOKE", "GALE_HOLD"})


def within_marine_window(dispatch_ts: int, window_start: int, window_end: int) -> bool:
    """Half-open offshore window [window_start, window_end) membership."""
    return window_start <= dispatch_ts < window_end


def decode_slot_payload(raw: dict[str, Any]) -> MarineSlotEvent:
    caps = tuple(sorted({str(c).strip().lower() for c in raw.get("capabilities", ()) if str(c).strip()}))
    return MarineSlotEvent(
        event_seq=int(raw["event_seq"]),
        turbine_id=str(raw["turbine_id"]).strip().upper(),
        substation_cluster=str(raw["substation_cluster"]).strip().upper(),
        blade_model=str(raw["blade_model"]).strip().upper(),
        mw_rating=float(raw["mw_rating"]),
        required_vessel_draft_m=float(raw["required_vessel_draft_m"]),
        wave_limit_m=float(raw["wave_limit_m"]),
        wind_speed_ms=float(raw["wind_speed_ms"]),
        window_start=int(raw["window_start"]),
        window_end=int(raw["window_end"]),
        forecast_issued_ts=int(raw["forecast_issued_ts"]),
        action=str(raw.get("action", "OPEN")).strip().upper(),
        capabilities=caps,
    )


def inspect_slot_event(
    slot: MarineSlotEvent,
    bulletin_cutoff_ts: int,
    raise_on_leakage: bool = False,
) -> RejectedSlotNotice | None:
    if slot.action not in ALLOWED_ACTIONS:
        return RejectedSlotNotice(slot.event_seq, slot.turbine_id, "BAD_ACTION", slot.action)
    if not slot.turbine_id or not slot.substation_cluster:
        return RejectedSlotNotice(slot.event_seq, slot.turbine_id, "EMPTY_IDENTITY", "missing turbine or cluster")
    if slot.window_start >= slot.window_end:
        return RejectedSlotNotice(
            slot.event_seq,
            slot.turbine_id,
            "DEGENERATE_MARINE_WINDOW",
            f"[{slot.window_start}, {slot.window_end}) empty",
        )
    if slot.mw_rating <= 0.0 or slot.required_vessel_draft_m <= 0.0 or slot.wave_limit_m <= 0.0:
        return RejectedSlotNotice(
            slot.event_seq,
            slot.turbine_id,
            "NON_POSITIVE_MARINE_PARAM",
            f"mw={slot.mw_rating}, draft={slot.required_vessel_draft_m}, wave={slot.wave_limit_m}",
        )
    if slot.wind_speed_ms < 0.0:
        return RejectedSlotNotice(slot.event_seq, slot.turbine_id, "NEGATIVE_WIND", f"wind={slot.wind_speed_ms}")
    if slot.forecast_issued_ts > bulletin_cutoff_ts:
        if raise_on_leakage:
            raise ForecastLeakageAlert(
                "FORECAST_HORIZON_LEAKAGE",
                f"seq={slot.event_seq} issued={slot.forecast_issued_ts} > cutoff={bulletin_cutoff_ts}",
            )
        return RejectedSlotNotice(
            slot.event_seq,
            slot.turbine_id,
            "FORECAST_HORIZON_LEAKAGE",
            f"issued={slot.forecast_issued_ts} > cutoff={bulletin_cutoff_ts}",
        )
    return None


def fold_marine_feed(
    slots: list[MarineSlotEvent],
    bulletin_cutoff_ts: int,
    raise_on_leakage: bool = False,
) -> tuple[list[MarineSlotEvent], list[RejectedSlotNotice], dict[str, MarineSlotEvent], list[str]]:
    valid: list[MarineSlotEvent] = []
    rejected: list[RejectedSlotNotice] = []
    latest_map: dict[str, MarineSlotEvent] = {}
    seen_seqs: set[int] = set()

    for slot in sorted(slots, key=lambda x: (x.event_seq, x.forecast_issued_ts)):
        if slot.event_seq in seen_seqs:
            rejected.append(RejectedSlotNotice(slot.event_seq, slot.turbine_id, "DUPLICATE_SEQ", str(slot.event_seq)))
            continue
        seen_seqs.add(slot.event_seq)
        err = inspect_slot_event(slot, bulletin_cutoff_ts=bulletin_cutoff_ts, raise_on_leakage=raise_on_leakage)
        if err is not None:
            rejected.append(err)
            continue
        valid.append(slot)
        prior = latest_map.get(slot.turbine_id)
        if prior is None or slot.event_seq >= prior.event_seq:
            latest_map[slot.turbine_id] = slot

    revoked = sorted(
        tid for tid, ev in latest_map.items() if ev.action in {"REVOKE", "GALE_HOLD"}
    )
    return valid, rejected, latest_map, revoked
