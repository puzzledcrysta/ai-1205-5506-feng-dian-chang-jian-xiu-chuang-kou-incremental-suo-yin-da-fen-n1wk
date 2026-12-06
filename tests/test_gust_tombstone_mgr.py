"""Unit tests for M3 gust_tombstone_mgr."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from wind_turbine_index.blade_inverted_seg.contracts import BladeInvertedSegment, TurbineSlotPosting
from wind_turbine_index.core import WindRulesetConfig, WindSqliteVault
from wind_turbine_index.gust_tombstone_mgr import GustTombstone, GustTombstoneMgrService
from wind_turbine_index.nacelle_slot_feed.contracts import MarineSlotEvent


class TestGustTombstoneMgr(unittest.TestCase):
    def _ruleset(self) -> WindRulesetConfig:
        return WindRulesetConfig("w", (4.0, 8.0, 15.0), 2.4, 14.5, 1.0, 0.2, {"wave_margin": 0.4, "window_span": 0.3, "mw_priority": 0.3})

    def _segment(self) -> BladeInvertedSegment:
        p1 = TurbineSlotPosting("WTG-A04", "SUB-N", "V236", 15.0, 2, 4.0, 2.1, 9.0, 100, 500, ("crane",), 1)
        p2 = TurbineSlotPosting("WTG-B12", "SUB-E", "MYSE", 8.0, 1, 3.0, 2.3, 8.0, 100, 500, ("ctv",), 2)
        return BladeInvertedSegment(
            seg_name="seg-0",
            epoch_label="ep1",
            snapshot_hash="sh1",
            entries={"WTG-A04": p1, "WTG-B12": p2},
            cluster_postings={"SUB-N": ("WTG-A04",), "SUB-E": ("WTG-B12",)},
            mw_tier_postings={2: ("WTG-A04",), 1: ("WTG-B12",)},
            capability_postings={"crane": ("WTG-A04",), "ctv": ("WTG-B12",)},
            evicted_ids=frozenset(),
            aggregate_mw=23.0,
            segment_checksum="chk0",
        )

    def test_register_evictions_from_gust_and_revoke(self) -> None:
        mgr = GustTombstoneMgrService(ruleset=self._ruleset())
        events = {
            "WTG-1": MarineSlotEvent(1, "WTG-1", "SUB-N", "M", 10.0, 3.0, 2.0, 17.0, 10, 50, 5, "OPEN", ()),
            "WTG-2": MarineSlotEvent(2, "WTG-2", "SUB-N", "M", 10.0, 3.0, 2.0, 8.0, 10, 50, 5, "REVOKE", ()),
            "WTG-3": MarineSlotEvent(3, "WTG-3", "SUB-N", "M", 10.0, 3.0, 2.0, 8.0, 10, 50, 5, "OPEN", ()),
        }
        tombs = mgr.register_evictions(events)
        self.assertEqual([t.turbine_id for t in tombs], ["WTG-1", "WTG-2"])

    def test_purge_removes_evicted_postings_and_updates_mw(self) -> None:
        mgr = GustTombstoneMgrService(ruleset=self._ruleset())
        seg = self._segment()
        purged_seg, outcome = mgr.purge_segment(seg, tombstones=[GustTombstone("WTG-A04", 1, "SQUALL")], force_purge=True)
        self.assertTrue(outcome.purged)
        self.assertEqual(outcome.evicted_turbines, ("WTG-A04",))
        self.assertEqual(outcome.remaining_mw, 8.0)
        self.assertNotIn("SUB-N", purged_seg.cluster_postings)

    def test_purge_noop_when_tombstone_unmatched(self) -> None:
        mgr = GustTombstoneMgrService(ruleset=self._ruleset())
        seg = self._segment()
        kept_seg, outcome = mgr.purge_segment(seg, tombstones=[GustTombstone("WTG-Z99", 9, "NONE")], force_purge=False)
        self.assertFalse(outcome.purged)
        self.assertEqual(outcome.remaining_slots, 2)
        self.assertEqual(kept_seg.aggregate_mw, 23.0)

    def test_vault_eviction_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "evict.db"
            m1 = GustTombstoneMgrService(vault=WindSqliteVault(db), ruleset=self._ruleset())
            m1.register_evictions({}, explicit_revokes={"WTG-B12"}, reason_label="LIGHTNING_HOLD", epoch_num=1)
            m2 = GustTombstoneMgrService(vault=WindSqliteVault(db), ruleset=self._ruleset())
            loaded = m2.fetch_evictions()
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0].evict_reason, "LIGHTNING_HOLD")

    def test_eviction_ratio_computed_accurately(self) -> None:
        mgr = GustTombstoneMgrService(ruleset=self._ruleset())
        _, outcome = mgr.purge_segment(self._segment(), tombstones=[GustTombstone("WTG-B12", 2, "GALE")], force_purge=True)
        self.assertAlmostEqual(outcome.eviction_ratio, 0.5, places=6)

    def test_purge_updates_segment_checksum(self) -> None:
        mgr = GustTombstoneMgrService(ruleset=self._ruleset())
        seg = self._segment()
        purged, _ = mgr.purge_segment(seg, tombstones=[GustTombstone("WTG-B12", 2, "GALE")], force_purge=True)
        self.assertNotEqual(purged.segment_checksum, seg.segment_checksum)


if __name__ == "__main__":
    unittest.main()
