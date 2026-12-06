"""Public service facade for marine nacelle maintenance window ingestion."""

from __future__ import annotations

import json
from typing import Any

from wind_turbine_index.core import WindSqliteVault, hash_canonical_object
from wind_turbine_index.nacelle_slot_feed.contracts import FeedIngestionReport, MarineSlotEvent
from wind_turbine_index.nacelle_slot_feed.marine_window_parser import (
    decode_slot_payload,
    fold_marine_feed,
    within_marine_window,
)


class NacelleSlotFeedService:
    """Ingests offshore maintenance window increments and guards forecast cutoffs."""

    def __init__(self, vault: WindSqliteVault | None = None) -> None:
        self._vault = vault

    def ingest_raw_feed(
        self,
        raw_slots: list[dict[str, Any]],
        bulletin_cutoff_ts: int,
        raise_on_leakage: bool = False,
        save_to_vault: bool = True,
    ) -> FeedIngestionReport:
        decoded = [decode_slot_payload(item) for item in raw_slots]
        return self.ingest_slot_events(
            decoded,
            bulletin_cutoff_ts=bulletin_cutoff_ts,
            raise_on_leakage=raise_on_leakage,
            save_to_vault=save_to_vault,
        )

    def ingest_slot_events(
        self,
        events: list[MarineSlotEvent],
        bulletin_cutoff_ts: int,
        raise_on_leakage: bool = False,
        save_to_vault: bool = True,
    ) -> FeedIngestionReport:
        valid, rejected, latest_map, revoked = fold_marine_feed(
            events,
            bulletin_cutoff_ts=bulletin_cutoff_ts,
            raise_on_leakage=raise_on_leakage,
        )
        if save_to_vault and self._vault is not None and valid:
            rows = [
                (
                    ev.event_seq,
                    ev.turbine_id,
                    ev.action,
                    ev.forecast_issued_ts,
                    json.dumps(ev.as_dict(), sort_keys=True, ensure_ascii=False),
                )
                for ev in valid
            ]
            self._vault.save_slot_rows(rows)

        fingerprint = hash_canonical_object(
            {
                "cutoff": bulletin_cutoff_ts,
                "seqs": [ev.event_seq for ev in valid],
                "revoked": revoked,
            }
        )
        return FeedIngestionReport(
            bulletin_cutoff_ts=bulletin_cutoff_ts,
            valid_events=tuple(valid),
            rejected_notices=tuple(rejected),
            active_by_turbine=latest_map,
            revoked_turbines=tuple(revoked),
            feed_fingerprint=fingerprint,
        )

    def replay_vault_feed(self, bulletin_cutoff_ts: int) -> FeedIngestionReport:
        if self._vault is None:
            return FeedIngestionReport(
                bulletin_cutoff_ts=bulletin_cutoff_ts,
                valid_events=(),
                rejected_notices=(),
                active_by_turbine={},
                revoked_turbines=(),
                feed_fingerprint=hash_canonical_object({"empty": True, "cutoff": bulletin_cutoff_ts}),
            )
        rows = self._vault.load_slot_rows()
        events = [decode_slot_payload(json.loads(r[4])) for r in rows]
        return self.ingest_slot_events(events, bulletin_cutoff_ts=bulletin_cutoff_ts, save_to_vault=False)

    @staticmethod
    def is_dispatch_inside_window(dispatch_ts: int, window_start: int, window_end: int) -> bool:
        return within_marine_window(dispatch_ts, window_start, window_end)
