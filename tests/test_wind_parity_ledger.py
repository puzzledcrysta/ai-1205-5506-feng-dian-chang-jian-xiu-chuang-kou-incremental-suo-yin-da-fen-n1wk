"""Unit tests for M7 wind_parity_ledger."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from wind_turbine_index.blade_inverted_seg.contracts import BladeInvertedSegment, TurbineSlotPosting
from wind_turbine_index.core import WindRulesetConfig, WindSqliteVault
from wind_turbine_index.crew_window_matcher.contracts import DispatchMatchOutcome, MatchedTurbineSlot
from wind_turbine_index.nacelle_slot_feed.contracts import MarineSlotEvent
from wind_turbine_index.wind_parity_ledger import WindParityLedgerService


class TestWindParityLedger(unittest.TestCase):
    def _ruleset(self) -> WindRulesetConfig:
        return WindRulesetConfig("w", (4.0, 8.0, 15.0), 2.4, 14.5, 1.0, 0.2, {"wave_margin": 0.4, "window_span": 0.3, "mw_priority": 0.3})

    def _slot(self, mw: float = 15.0) -> MarineSlotEvent:
        return MarineSlotEvent(1, "WTG-A04", "SUB-NORTH", "V236", mw, 4.0, 2.1, 9.0, 1000, 5000, 900, "OPEN", ("crane",))

    def _seg(self, mw: float = 15.0, snap: str = "sh-ok") -> BladeInvertedSegment:
        p = TurbineSlotPosting("WTG-A04", "SUB-NORTH", "V236", mw, 2, 4.0, 2.1, 9.0, 1000, 5000, ("crane",), 1)
        return BladeInvertedSegment("seg", "ep1", snap, {"WTG-A04": p}, {"SUB-NORTH": ("WTG-A04",)}, {2: ("WTG-A04",)}, {"crane": ("WTG-A04",)}, frozenset(), mw, "chk")

    def test_parity_passes_on_aligned_state(self) -> None:
        svc = WindParityLedgerService(ruleset=self._ruleset())
        out = DispatchMatchOutcome(
            "R1",
            "ep1",
            "sh-ok",
            "MATCHED",
            False,
            (MatchedTurbineSlot("WTG-A04", "V236", 15.0, 2.1, 1000, 5000, 6.0, 1.0, 1),),
        )
        rep = svc.audit_parity(
            active_by_turbine={"WTG-A04": self._slot()},
            segment=self._seg(),
            evicted_turbines=set(),
            head_pointer={"epoch_num": 1, "snapshot_hash": "sh-ok"},
            match_outcomes=[out],
            checked_ts=2000,
        )
        self.assertTrue(rep.consistent)
        self.assertEqual(rep.aggregate_mw, 15.0)

    def test_detects_evicted_turbine_still_in_segment(self) -> None:
        svc = WindParityLedgerService(ruleset=self._ruleset())
        rep = svc.audit_parity({}, self._seg(), {"WTG-A04"}, None, [], 2000)
        self.assertFalse(rep.consistent)
        self.assertEqual(rep.discrepancies[0].code, "EVICTED_TURBINE_STILL_IN_SEGMENT")

    def test_detects_router_snapshot_hash_drift(self) -> None:
        svc = WindParityLedgerService(ruleset=self._ruleset())
        rep = svc.audit_parity(
            {"WTG-A04": self._slot()},
            self._seg(snap="sh-new"),
            set(),
            {"epoch_num": 1, "snapshot_hash": "sh-old"},
            [],
            2000,
        )
        self.assertFalse(rep.consistent)
        self.assertEqual(rep.discrepancies[0].code, "ROUTER_SNAPSHOT_HASH_DRIFT")

    def test_detects_matcher_stale_snapshot_hash(self) -> None:
        svc = WindParityLedgerService(ruleset=self._ruleset())
        stale_out = DispatchMatchOutcome("R1", "ep1", "sh-stale", "MATCHED", True, ())
        rep = svc.audit_parity(
            {"WTG-A04": self._slot()},
            self._seg(snap="sh-ok"),
            set(),
            {"epoch_num": 1, "snapshot_hash": "sh-ok"},
            [stale_out],
            2000,
        )
        self.assertFalse(rep.consistent)
        self.assertEqual(rep.discrepancies[0].code, "MATCHER_STALE_SNAPSHOT_HASH")

    def test_detects_mw_rating_mismatch(self) -> None:
        svc = WindParityLedgerService(ruleset=self._ruleset())
        rep = svc.audit_parity({"WTG-A04": self._slot(mw=11.0)}, self._seg(mw=15.0), set(), None, [], 2000)
        self.assertFalse(rep.consistent)
        self.assertEqual(rep.discrepancies[0].code, "MW_RATING_MISMATCH")

    def test_parity_records_persist_to_sqlite_vault(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = WindSqliteVault(Path(tmp) / "par.db")
            svc = WindParityLedgerService(vault=vault, ruleset=self._ruleset())
            svc.audit_parity({"WTG-A04": self._slot()}, self._seg(), set(), {"epoch_num": 1, "snapshot_hash": "sh-ok"}, [], 2000)
            hist = svc.history()
            self.assertEqual(len(hist), 1)
            self.assertEqual(hist[0]["check_kind"], "FULL_PARITY")


if __name__ == "__main__":
    unittest.main()
