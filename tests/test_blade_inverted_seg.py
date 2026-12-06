"""Unit tests for M2 blade_inverted_seg."""

from __future__ import annotations

import unittest

from wind_turbine_index.blade_inverted_seg import BladeInvertedSegService, VesselMatchFilter
from wind_turbine_index.core import WindRulesetConfig
from wind_turbine_index.nacelle_slot_feed.contracts import MarineSlotEvent


class TestBladeInvertedSeg(unittest.TestCase):
    def _ruleset(self) -> WindRulesetConfig:
        return WindRulesetConfig(
            ruleset_name="test-wind",
            mw_rating_tiers=(4.0, 6.0, 8.0, 11.0, 15.0),
            max_safe_wave_m=2.4,
            max_safe_wind_ms=14.5,
            softmax_beta=1.1,
            eviction_ratio_trigger=0.2,
            utility_coefficients={"wave_margin": 0.4, "window_span": 0.3, "mw_priority": 0.3},
        )

    def _events(self) -> dict[str, MarineSlotEvent]:
        return {
            "WTG-A04": MarineSlotEvent(1, "WTG-A04", "SUB-NORTH", "V236-15MW", 15.0, 4.2, 2.1, 9.5, 1000, 4000, 900, "OPEN", ("jackup_crane", "blade_rope")),
            "WTG-A09": MarineSlotEvent(2, "WTG-A09", "SUB-NORTH", "SG-11MW", 11.0, 3.2, 1.8, 10.2, 1000, 3000, 900, "OPEN", ("ctv_transfer",)),
            "WTG-A15": MarineSlotEvent(3, "WTG-A15", "SUB-NORTH", "SG-11MW", 11.0, 3.2, 1.8, 16.0, 1000, 3000, 900, "OPEN", ("ctv_transfer",)),
        }

    def test_high_wind_speed_excluded_during_build(self) -> None:
        svc = BladeInvertedSegService(ruleset=self._ruleset())
        seg, _ = svc.get_or_build("s1", "ep1", "h1", self._events())
        self.assertIn("WTG-A04", seg.entries)
        self.assertNotIn("WTG-A15", seg.entries)

    def test_vessel_draft_and_wave_limit_filtering(self) -> None:
        svc = BladeInvertedSegService(ruleset=self._ruleset())
        seg, _ = svc.get_or_build("s1", "ep1", "h1", self._events())
        hits_shallow = svc.search_segment(seg, VesselMatchFilter("SUB-NORTH", 8.0, 3.5, 1.5, 1500))
        self.assertEqual([h.turbine_id for h in hits_shallow], ["WTG-A09"])
        hits_rough = svc.search_segment(seg, VesselMatchFilter("SUB-NORTH", 8.0, 4.5, 2.0, 1500))
        self.assertEqual([h.turbine_id for h in hits_rough], ["WTG-A04"])

    def test_half_open_window_end_excluded(self) -> None:
        """Dispatch exactly at window_end=3000 excludes WTG-A09 under [1000, 3000)."""
        svc = BladeInvertedSegService(ruleset=self._ruleset())
        seg, _ = svc.get_or_build("s1", "ep1", "h1", self._events())
        hits = svc.search_segment(seg, VesselMatchFilter("SUB-NORTH", 8.0, 4.5, 1.2, 3000))
        self.assertEqual([h.turbine_id for h in hits], ["WTG-A04"])

    def test_capability_inverted_intersection(self) -> None:
        svc = BladeInvertedSegService(ruleset=self._ruleset())
        seg, _ = svc.get_or_build("s1", "ep1", "h1", self._events())
        hits = svc.search_segment(
            seg,
            VesselMatchFilter("SUB-NORTH", 8.0, 4.5, 1.2, 1500, required_capabilities=("jackup_crane",)),
        )
        self.assertEqual([h.turbine_id for h in hits], ["WTG-A04"])

    def test_evicted_ids_omitted_from_segment(self) -> None:
        svc = BladeInvertedSegService(ruleset=self._ruleset())
        seg, _ = svc.get_or_build("s1", "ep1", "h1", self._events(), evicted_ids={"WTG-A04"})
        self.assertNotIn("WTG-A04", seg.entries)
        self.assertEqual(seg.aggregate_mw, 11.0)

    def test_segment_cache_eviction_on_new_snapshot_hash(self) -> None:
        svc = BladeInvertedSegService(ruleset=self._ruleset())
        _, hit1 = svc.get_or_build("s1", "ep1", "hash-1", self._events())
        _, hit2 = svc.get_or_build("s1", "ep1", "hash-1", self._events())
        _, hit3 = svc.get_or_build("s1", "ep2", "hash-2", self._events())
        self.assertFalse(hit1)
        self.assertTrue(hit2)
        self.assertFalse(hit3)


if __name__ == "__main__":
    unittest.main()
