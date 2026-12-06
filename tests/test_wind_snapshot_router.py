"""Unit tests for M4 wind_snapshot_router."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from wind_turbine_index.blade_inverted_seg.contracts import BladeInvertedSegment, TurbineSlotPosting
from wind_turbine_index.core import EpochCasMismatch, MarineWindowConflict, WindSqliteVault
from wind_turbine_index.wind_snapshot_router import WindSnapshotRouterService


class TestWindSnapshotRouter(unittest.TestCase):
    def _seg(self, label: str = "ep1", mw: float = 15.0) -> BladeInvertedSegment:
        p = TurbineSlotPosting("WTG-A04", "SUB-N", "V236", mw, 4, 4.0, 2.1, 9.0, 1000, 5000, ("crane",), 1)
        return BladeInvertedSegment(f"seg-{label}", label, "draft", {"WTG-A04": p}, {"SUB-N": ("WTG-A04",)}, {4: ("WTG-A04",)}, {"crane": ("WTG-A04",)}, frozenset(), mw, f"chk-{label}-{mw}")

    def test_cas_lock_rejects_stale_promotion(self) -> None:
        """Stale expected_lock_version fails CAS check under SQLite WAL BEGIN IMMEDIATE."""
        with tempfile.TemporaryDirectory() as tmp:
            router = WindSnapshotRouterService(vault=WindSqliteVault(Path(tmp) / "r.db"))
            p1 = router.promote_snapshot("ep-1", self._seg("ep-1"), [], 1000, 8000, 1000)
            self.assertEqual(p1.lock_version, 1)
            with self.assertRaises(EpochCasMismatch):
                router.promote_snapshot("ep-2", self._seg("ep-2"), [], 2000, 8000, 2000, expected_lock_version=0)

    def test_overlapping_backdated_epoch_rejected(self) -> None:
        """Backdated snapshot epoch overlapping active validity interval raises MarineWindowConflict."""
        with tempfile.TemporaryDirectory() as tmp:
            router = WindSnapshotRouterService(vault=WindSqliteVault(Path(tmp) / "ov.db"))
            router.promote_snapshot("ep-1", self._seg("ep-1"), [], 2000, 8000, 2000)
            with self.assertRaises(MarineWindowConflict):
                router.promote_snapshot("ep-back", self._seg("ep-back"), [], 1500, 5000, 1500, expected_lock_version=1)

    def test_forward_epoch_retires_prior_at_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            router = WindSnapshotRouterService(vault=WindSqliteVault(Path(tmp) / "fwd.db"))
            router.promote_snapshot("ep-1", self._seg("ep-1"), [], 1000, 8000, 1000)
            router.promote_snapshot("ep-2", self._seg("ep-2"), [], 3000, 8000, 3000, expected_lock_version=1)
            epochs = router.all_epochs()
            self.assertEqual(epochs[0].valid_until, 3000)
            self.assertEqual(epochs[0].lifecycle_state, "RETIRED")
            self.assertEqual(epochs[1].lifecycle_state, "ONLINE")

    def test_atomic_manifest_written_to_disk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ep_dir = Path(tmp) / "ep_json"
            router = WindSnapshotRouterService(vault=WindSqliteVault(Path(tmp) / "m.db"), epoch_dir=ep_dir)
            promo = router.promote_snapshot("ep-disk", self._seg("ep-disk"), [], 1000, 8000, 1000)
            self.assertIsNotNone(promo.manifest_file)
            data = json.loads(Path(promo.manifest_file).read_text(encoding="utf-8"))
            self.assertEqual(data["epoch"]["snapshot_hash"], promo.epoch.snapshot_hash)

    def test_rollback_to_prior_epoch_updates_head(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            router = WindSnapshotRouterService(vault=WindSqliteVault(Path(tmp) / "rb.db"))
            p1 = router.promote_snapshot("ep-1", self._seg("ep-1"), [], 1000, 8000, 1000)
            p2 = router.promote_snapshot("ep-2", self._seg("ep-2"), [], 2000, 8000, 2000, expected_lock_version=1)
            rb = router.rollback_to_epoch(p1.epoch.epoch_num, expected_lock_version=p2.lock_version, reason="GALE_TEST", ts=2500)
            self.assertEqual(rb.epoch.epoch_num, p1.epoch.epoch_num)
            self.assertEqual(rb.lock_version, 3)

    def test_duplicate_epoch_label_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            router = WindSnapshotRouterService(vault=WindSqliteVault(Path(tmp) / "dup.db"))
            router.promote_snapshot("same-ep", self._seg("same-ep"), [], 1000, 8000, 1000)
            with self.assertRaises(EpochCasMismatch):
                router.promote_snapshot("same-ep", self._seg("same-ep"), [], 2000, 8000, 2000, expected_lock_version=1)


if __name__ == "__main__":
    unittest.main()
