"""Public service facade for offshore wind parity reconciliation and audit ledger."""

from __future__ import annotations

from wind_turbine_index.blade_inverted_seg.contracts import BladeInvertedSegment
from wind_turbine_index.core import WindRulesetConfig, WindSqliteVault, load_wind_ruleset
from wind_turbine_index.crew_window_matcher.contracts import DispatchMatchOutcome
from wind_turbine_index.nacelle_slot_feed.contracts import MarineSlotEvent
from wind_turbine_index.wind_parity_ledger.contracts import WindParityReport
from wind_turbine_index.wind_parity_ledger.ledger_reconciler import reconcile_wind_parity


class WindParityLedgerService:
    """Reconciles slot feeds, segments, router epochs, and matcher outcomes."""

    def __init__(
        self,
        vault: WindSqliteVault | None = None,
        ruleset: WindRulesetConfig | None = None,
    ) -> None:
        self._vault = vault
        self._rules = ruleset or load_wind_ruleset()

    def audit_parity(
        self,
        active_by_turbine: dict[str, MarineSlotEvent],
        segment: BladeInvertedSegment,
        evicted_turbines: set[str],
        head_pointer: dict | None,
        match_outcomes: list[DispatchMatchOutcome],
        checked_ts: int,
        epoch_num: int | None = None,
    ) -> WindParityReport:
        report = reconcile_wind_parity(
            active_by_turbine=active_by_turbine,
            segment=segment,
            evicted_turbines=evicted_turbines,
            max_safe_wind_ms=self._rules.max_safe_wind_ms,
            head_pointer=head_pointer,
            match_outcomes=match_outcomes,
            checked_ts=checked_ts,
        )
        if self._vault is not None:
            resolved_epoch = epoch_num if epoch_num is not None else int((head_pointer or {}).get("epoch_num", 0))
            self._vault.write_parity_record(
                epoch_num=resolved_epoch,
                snapshot_hash=report.snapshot_hash,
                check_kind="FULL_PARITY",
                summary=report.as_dict(),
                checked_ts=checked_ts,
            )
        return report

    def history(self) -> list[dict]:
        if self._vault is None:
            return []
        return self._vault.load_parity_records()
