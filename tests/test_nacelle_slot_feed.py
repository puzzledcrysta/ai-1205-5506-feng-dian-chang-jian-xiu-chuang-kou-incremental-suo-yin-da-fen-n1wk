"""Unit tests for M1 nacelle_slot_feed."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from wind_turbine_index.core import ForecastLeakageAlert, WindSqliteVault
from wind_turbine_index.nacelle_slot_feed import NacelleSlotFeedService


class TestNacelleSlotFeed(unittest.TestCase):
    def _slot(self, seq: int = 1, issued_ts: int = 900, action: str = "OPEN") -> dict:
        return {
            "event_seq": seq,
            "turbine_id": "WTG-A04",
            "substation_cluster": "SUB-NORTH",
            "blade_model": "V236-15MW",
            "mw_rating": 15.0,
            "required_vessel_draft_m": 4.0,
            "wave_limit_m": 2.2,
            "wind_speed_ms": 9.0,
            "window_start": 1000,
            "window_end": 4600,
            "forecast_issued_ts": issued_ts,
            "action": action,
            "capabilities": ["jackup_crane", "blade_rope"],
        }

    def test_half_open_marine_window(self) -> None:
        """Marine maintenance window [window_start, window_end) excludes window_end."""
        self.assertTrue(NacelleSlotFeedService.is_dispatch_inside_window(1000, 1000, 4600))
        self.assertTrue(NacelleSlotFeedService.is_dispatch_inside_window(4599, 1000, 4600))
        self.assertFalse(NacelleSlotFeedService.is_dispatch_inside_window(4600, 1000, 4600))
        self.assertFalse(NacelleSlotFeedService.is_dispatch_inside_window(999, 1000, 4600))

    def test_future_forecast_leakage_isolated(self) -> None:
        """Future forecast beyond bulletin_cutoff_ts is rejected without mutating state."""
        svc = NacelleSlotFeedService()
        ok_slot = self._slot(seq=10, issued_ts=950)
        leak_slot = self._slot(seq=11, issued_ts=1500)
        leak_slot["wind_speed_ms"] = 2.0

        rep = svc.ingest_raw_feed([ok_slot, leak_slot], bulletin_cutoff_ts=1000, raise_on_leakage=False, save_to_vault=False)
        self.assertEqual(len(rep.valid_events), 1)
        self.assertEqual(len(rep.rejected_notices), 1)
        self.assertEqual(rep.rejected_notices[0].fault_code, "FORECAST_HORIZON_LEAKAGE")
        self.assertEqual(rep.active_by_turbine["WTG-A04"].wind_speed_ms, 9.0)

    def test_future_forecast_strict_raises_alert(self) -> None:
        svc = NacelleSlotFeedService()
        with self.assertRaises(ForecastLeakageAlert):
            svc.ingest_raw_feed([self._slot(seq=12, issued_ts=2000)], bulletin_cutoff_ts=1000, raise_on_leakage=True, save_to_vault=False)

    def test_duplicate_seq_and_bad_bounds_rejected(self) -> None:
        svc = NacelleSlotFeedService()
        s1 = self._slot(seq=5, issued_ts=900)
        s_dup = self._slot(seq=5, issued_ts=920)
        s_bad_win = self._slot(seq=6, issued_ts=900)
        s_bad_win["window_start"] = 5000
        rep = svc.ingest_raw_feed([s1, s_dup, s_bad_win], bulletin_cutoff_ts=1000, save_to_vault=False)
        faults = {n.fault_code for n in rep.rejected_notices}
        self.assertEqual(faults, {"DUPLICATE_SEQ", "DEGENERATE_MARINE_WINDOW"})

    def test_revoke_action_tracked_in_revoked_turbines(self) -> None:
        svc = NacelleSlotFeedService()
        s1 = self._slot(seq=1, issued_ts=900, action="OPEN")
        s2 = self._slot(seq=2, issued_ts=950, action="REVOKE")
        rep = svc.ingest_raw_feed([s1, s2], bulletin_cutoff_ts=1000, save_to_vault=False)
        self.assertEqual(rep.revoked_turbines, ("WTG-A04",))

    def test_vault_persistence_and_replay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = WindSqliteVault(Path(tmp) / "feed.db")
            svc = NacelleSlotFeedService(vault=vault)
            rep1 = svc.ingest_raw_feed([self._slot(seq=7, issued_ts=900)], bulletin_cutoff_ts=1000, save_to_vault=True)
            rep2 = svc.replay_vault_feed(bulletin_cutoff_ts=1000)
            self.assertEqual(rep1.feed_fingerprint, rep2.feed_fingerprint)
            self.assertIn("WTG-A04", rep2.active_by_turbine)


if __name__ == "__main__":
    unittest.main()
