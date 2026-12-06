"""Unit tests for M6 storm_revoke_engine."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from wind_turbine_index.blade_inverted_seg.contracts import BladeInvertedSegment, TurbineSlotPosting
from wind_turbine_index.core import EpochCasMismatch, WindRulesetConfig, WindSqliteVault
from wind_turbine_index.gust_tombstone_mgr import GustTombstoneMgrService
from wind_turbine_index.storm_revoke_engine import GaleRevokeCommand, StormRevokeEngineService
from wind_turbine_index.wind_snapshot_router import WindSnapshotRouterService


class TestStormRevokeEngine(unittest.TestCase):
    def _ruleset(self) -> WindRulesetConfig:
        return WindRulesetConfig("w", (4.0, 8.0, 15.0), 2.4, 14.5, 1.0, 0.2, {"wave_margin": 0.4, "window_span": 0.3, "mw_priority": 0.3})

    def _segment(self) -> BladeInvertedSegment:
        t1 = TurbineSlotPosting("WTG-A04", "SUB-NORTH", "V236", 15.0, 2, 4.0, 2.1, 9.8, 1000, 6000, ("crane",), 1)
        t2 = TurbineSlotPosting("WTG-A09", "SUB-NORTH", "SG11", 11.0, 2, 3.5, 1.9, 12.2, 1000, 6000, ("ctv",), 2)
        t3 = TurbineSlotPosting("WTG-B12", "SUB-EAST", "MYSE", 8.0, 1, 3.0, 2.3, 8.0, 1000, 6000, ("ctv",), 3)
        return BladeInvertedSegment(
            "seg-0",
            "ep-1",
            "h0",
            {"WTG-A04": t1, "WTG-A09": t2, "WTG-B12": t3},
            {"SUB-NORTH": ("WTG-A04", "WTG-A09"), "SUB-EAST": ("WTG-B12",)},
            {1: ("WTG-B12",), 2: ("WTG-A04", "WTG-A09")},
            {"crane": ("WTG-A04",), "ctv": ("WTG-A09", "WTG-B12")},
            frozenset(),
            34.0,
            "chk0",
        )

    def _wire(self, tmp: str) -> tuple[WindSnapshotRouterService, StormRevokeEngineService]:
        vault = WindSqliteVault(Path(tmp) / "storm.db")
        rules = self._ruleset()
        router = WindSnapshotRouterService(vault=vault, ruleset=rules, epoch_dir=Path(tmp) / "ep")
        evict = GustTombstoneMgrService(vault=vault, ruleset=rules)
        storm = StormRevokeEngineService(vault=vault, router=router, eviction_mgr=evict)
        return router, storm

    def test_gale_revoke_removes_gust_exceeded_turbines_in_target_cluster(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            router, storm = self._wire(tmp)
            seg = self._segment()
            p1 = router.promote_snapshot("ep-1", seg, [], 1000, 8000, 1000)
            new_seg, manifest = storm.revoke_on_gale_warning(
                seg,
                GaleRevokeCommand("GALE-1", "SQUALL", ("SUB-NORTH",), 11.0, 1500, p1.lock_version),
                valid_from=1500,
                valid_until=8000,
            )
            self.assertEqual(manifest.revoked_turbines, ("WTG-A09",))
            self.assertNotIn("WTG-A09", new_seg.entries)
            self.assertIn("WTG-A04", new_seg.entries)

    def test_stale_lock_version_rejected_on_storm_revoke(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            router, storm = self._wire(tmp)
            seg = self._segment()
            router.promote_snapshot("ep-1", seg, [], 1000, 8000, 1000)
            with self.assertRaises(EpochCasMismatch):
                storm.revoke_on_gale_warning(
                    seg,
                    GaleRevokeCommand("GALE-2", "SQUALL", ("SUB-NORTH",), 10.0, 1500, expected_lock_version=9),
                    valid_from=1500,
                    valid_until=8000,
                )

    def test_revert_only_mode_restores_prior_epoch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            router, storm = self._wire(tmp)
            seg = self._segment()
            p1 = router.promote_snapshot("ep-1", seg, [], 1000, 8000, 1000)
            p2 = router.promote_snapshot("ep-2", seg, [], 1200, 8000, 1200, expected_lock_version=p1.lock_version)
            _, manifest = storm.revoke_on_gale_warning(
                seg,
                GaleRevokeCommand("GALE-3", "REVERT", ("SUB-NORTH",), 9.0, 1500, p2.lock_version, revert_only=True),
                valid_from=1500,
                valid_until=8000,
            )
            self.assertEqual(manifest.target_epoch, p1.epoch.epoch_num)

    def test_revoke_manifest_persisted_in_vault(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            router, storm = self._wire(tmp)
            seg = self._segment()
            p1 = router.promote_snapshot("ep-1", seg, [], 1000, 8000, 1000)
            _, manifest = storm.revoke_on_gale_warning(
                seg,
                GaleRevokeCommand("GALE-4", "THUNDER_CELL", ("SUB-EAST",), 7.0, 1500, p1.lock_version),
                valid_from=1500,
                valid_until=8000,
            )
            saved = storm.list_manifests()
            self.assertEqual(len(saved), 1)
            self.assertEqual(saved[0]["manifest_id"], manifest.manifest_id)

    def test_uninitialized_head_raises_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, storm = self._wire(tmp)
            with self.assertRaises(EpochCasMismatch):
                storm.revoke_on_gale_warning(
                    self._segment(),
                    GaleRevokeCommand("GALE-5", "SQUALL", ("SUB-NORTH",), 10.0, 1500, 0),
                    valid_from=1500,
                    valid_until=8000,
                )

    def test_revoke_emits_distinct_snapshot_hash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            router, storm = self._wire(tmp)
            seg = self._segment()
            p1 = router.promote_snapshot("ep-1", seg, [], 1000, 8000, 1000)
            new_seg, manifest = storm.revoke_on_gale_warning(
                seg,
                GaleRevokeCommand("GALE-6", "GALE", ("SUB-NORTH",), 9.0, 1500, p1.lock_version),
                valid_from=1500,
                valid_until=8000,
            )
            self.assertNotEqual(manifest.resulting_hash, p1.epoch.snapshot_hash)
            self.assertEqual(new_seg.snapshot_hash, manifest.resulting_hash)


if __name__ == "__main__":
    unittest.main()
