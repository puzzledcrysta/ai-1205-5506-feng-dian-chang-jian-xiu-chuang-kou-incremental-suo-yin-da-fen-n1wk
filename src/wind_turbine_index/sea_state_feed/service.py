"""Public service facade for late-arriving measured sea state record ingestion."""

from __future__ import annotations

from typing import Any

from wind_turbine_index.core import WindRulesetConfig, WindSqliteVault, load_wind_ruleset
from wind_turbine_index.sea_state_feed.contracts import (
    SeaStateIngestReport,
    SeaStateMeasurement,
    SeaStateOverlay,
)
from wind_turbine_index.sea_state_feed.sea_state_watch import (
    build_overlay,
    decode_sea_state_payload,
    fold_sea_state_records,
    latest_measurements_by_turbine,
)


class SeaStateFeedService:
    """Ingests measured gust/wave records, dedupes by record_id, and exposes the overlay."""

    def __init__(
        self,
        vault: WindSqliteVault | None = None,
        ruleset: WindRulesetConfig | None = None,
    ) -> None:
        self._vault = vault
        self._rules = ruleset or load_wind_ruleset()
        self._known_ids: set[str] = set()
        self._latest: dict[str, SeaStateMeasurement] = {}
        if self._vault is not None:
            self._restore_from_vault()

    def _restore_from_vault(self) -> None:
        rows = self._vault.load_sea_state_records()
        restored = [
            SeaStateMeasurement(
                record_id=str(r[0]),
                turbine_id=str(r[1]),
                substation_cluster=str(r[2]),
                measured_ts=int(r[3]),
                received_ts=int(r[4]),
                gust_ms=float(r[5]),
                wave_m=float(r[6]),
                record_seq=int(r[7]),
            )
            for r in rows
        ]
        self._known_ids = {m.record_id for m in restored}
        self._latest = latest_measurements_by_turbine(restored)

    def ingest_records(self, raw_records: list[dict[str, Any]]) -> SeaStateIngestReport:
        decoded = [decode_sea_state_payload(item) for item in raw_records]
        return self.ingest_measurements(decoded)

    def ingest_measurements(self, records: list[SeaStateMeasurement]) -> SeaStateIngestReport:
        accepted, rejected, duplicates = fold_sea_state_records(records, self._known_ids)
        if accepted and self._vault is not None:
            self._vault.save_sea_state_records(
                [
                    (
                        m.record_id,
                        m.turbine_id,
                        m.substation_cluster,
                        m.measured_ts,
                        m.received_ts,
                        m.gust_ms,
                        m.wave_m,
                        m.record_seq,
                    )
                    for m in accepted
                ]
            )
        for m in accepted:
            self._known_ids.add(m.record_id)
        if accepted:
            self._latest = latest_measurements_by_turbine([*self._latest.values(), *accepted])
        return SeaStateIngestReport(
            accepted=tuple(accepted),
            rejected=tuple(rejected),
            duplicate_record_ids=tuple(sorted(duplicates)),
            overlay_fingerprint=self.current_overlay().fingerprint,
        )

    def current_overlay(self) -> SeaStateOverlay:
        return build_overlay(self._latest)
