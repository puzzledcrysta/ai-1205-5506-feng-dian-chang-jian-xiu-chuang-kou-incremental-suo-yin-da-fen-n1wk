"""Unit tests for M8 sea_state_feed and the measured-data revoke/match integration."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from wind_turbine_index import OffshoreWindCoordinator
from wind_turbine_index.blade_inverted_seg.contracts import BladeInvertedSegment, TurbineSlotPosting
from wind_turbine_index.blade_inverted_seg.turbine_segment import filter_feasible_turbines
from wind_turbine_index.blade_inverted_seg.contracts import VesselMatchFilter
from wind_turbine_index.core import EpochCasMismatch, WindRulesetConfig, WindSqliteVault, WindVaultException
from wind_turbine_index.crew_window_matcher import CrewDispatchRequest, CrewWindowMatcherService
from wind_turbine_index.gust_tombstone_mgr import GustTombstoneMgrService
from wind_turbine_index.sea_state_feed import SeaStateFeedService, SeaStateMeasurement
from wind_turbine_index.sea_state_feed.sea_state_watch import build_overlay
from wind_turbine_index.server import spawn_wind_server
from wind_turbine_index.storm_revoke_engine import GaleRevokeCommand, StormRevokeEngineService
from wind_turbine_index.wind_snapshot_router import WindSnapshotRouterService


def _ruleset() -> WindRulesetConfig:
    return WindRulesetConfig(
        ruleset_name="sea-test",
        mw_rating_tiers=(4.0, 6.0, 8.0, 11.0, 15.0),
        max_safe_wave_m=2.4,
        max_safe_wind_ms=14.5,
        softmax_beta=1.0,
        eviction_ratio_trigger=0.2,
        utility_coefficients={"wave_margin": 0.4, "window_span": 0.3, "mw_priority": 0.3},
    )


def _measurement(
    record_id: str,
    turbine_id: str,
    gust_ms: float,
    wave_m: float,
    measured_ts: int = 2000,
    received_ts: int = 2500,
    record_seq: int = 1,
    cluster: str = "SUB-NORTH",
) -> SeaStateMeasurement:
    return SeaStateMeasurement(
        record_id=record_id,
        turbine_id=turbine_id,
        substation_cluster=cluster,
        measured_ts=measured_ts,
        received_ts=received_ts,
        gust_ms=gust_ms,
        wave_m=wave_m,
        record_seq=record_seq,
    )


class TestSeaStateFeed(unittest.TestCase):
    def test_ingest_validation_and_duplicate_idempotent(self) -> None:
        svc = SeaStateFeedService(ruleset=_ruleset())
        rep = svc.ingest_records(
            [
                {"record_id": "M-1", "turbine_id": "WTG-A04", "substation_cluster": "SUB-NORTH",
                 "measured_ts": 100, "received_ts": 200, "gust_ms": 12.0, "wave_m": 1.5, "record_seq": 1},
                {"record_id": "M-2", "turbine_id": "WTG-A04", "substation_cluster": "SUB-NORTH",
                 "measured_ts": 100, "received_ts": 200, "gust_ms": -1.0, "wave_m": 1.5, "record_seq": 2},
                {"record_id": "M-3", "turbine_id": "WTG-A04", "substation_cluster": "SUB-NORTH",
                 "measured_ts": 300, "received_ts": 200, "gust_ms": 9.0, "wave_m": 1.0, "record_seq": 3},
                {"record_id": "", "turbine_id": "WTG-A04", "substation_cluster": "SUB-NORTH",
                 "measured_ts": 100, "received_ts": 200, "gust_ms": 9.0, "wave_m": 1.0, "record_seq": 4},
            ]
        )
        self.assertEqual([m.record_id for m in rep.accepted], ["M-1"])
        self.assertEqual([n.fault_code for n in rep.rejected], ["NEGATIVE_SEA_STATE", "NEGATIVE_TRANSIT", "EMPTY_IDENTITY"])

        again = svc.ingest_records(
            [
                {"record_id": "M-1", "turbine_id": "WTG-A04", "substation_cluster": "SUB-NORTH",
                 "measured_ts": 100, "received_ts": 200, "gust_ms": 12.0, "wave_m": 1.5, "record_seq": 1},
            ]
        )
        self.assertEqual(again.accepted, ())
        self.assertEqual(again.duplicate_record_ids, ("M-1",))
        self.assertEqual(again.overlay_fingerprint, rep.overlay_fingerprint)

    def test_latest_measurement_wins_by_measured_ts_not_arrival(self) -> None:
        svc = SeaStateFeedService(ruleset=_ruleset())
        svc.ingest_measurements([_measurement("M-NEW", "WTG-A04", 15.3, 2.2, measured_ts=1200, record_seq=1)])
        # An older measurement arriving later must not displace the newer one.
        svc.ingest_measurements([_measurement("M-OLD", "WTG-A04", 10.1, 1.4, measured_ts=1100, record_seq=2)])
        overlay = svc.current_overlay()
        self.assertEqual(overlay.latest_by_turbine["WTG-A04"].record_id, "M-NEW")
        self.assertEqual(overlay.latest_by_turbine["WTG-A04"].gust_ms, 15.3)

    def test_overlay_persistence_across_service_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "sea.db"
            s1 = SeaStateFeedService(vault=WindSqliteVault(db), ruleset=_ruleset())
            rep = s1.ingest_measurements([_measurement("M-1", "WTG-A04", 15.3, 2.2)])
            s2 = SeaStateFeedService(vault=WindSqliteVault(db), ruleset=_ruleset())
            self.assertEqual(s2.current_overlay().fingerprint, rep.overlay_fingerprint)
            self.assertEqual(s2.current_overlay().latest_by_turbine["WTG-A04"].gust_ms, 15.3)
            # Re-ingesting the same record after restart stays a duplicate no-op.
            rep2 = s2.ingest_measurements([_measurement("M-1", "WTG-A04", 15.3, 2.2)])
            self.assertEqual(rep2.duplicate_record_ids, ("M-1",))


def _match_segment() -> BladeInvertedSegment:
    t1 = TurbineSlotPosting("WTG-A04", "SUB-NORTH", "V236", 15.0, 4, 4.0, 2.1, 9.5, 1000, 6000, ("crane",), 1)
    t2 = TurbineSlotPosting("WTG-W1", "SUB-NORTH", "V236", 12.0, 3, 4.0, 3.0, 8.0, 1000, 6000, ("crane",), 2)
    return BladeInvertedSegment(
        seg_name="seg-sea",
        epoch_label="ep1",
        snapshot_hash="snap-sea",
        entries={"WTG-A04": t1, "WTG-W1": t2},
        cluster_postings={"SUB-NORTH": ("WTG-A04", "WTG-W1")},
        mw_tier_postings={4: ("WTG-A04",), 3: ("WTG-W1",)},
        capability_postings={"crane": ("WTG-A04", "WTG-W1")},
        evicted_ids=frozenset(),
        aggregate_mw=27.0,
        segment_checksum="chk-sea",
    )


class TestMatchEntrySeaState(unittest.TestCase):
    def test_measured_gust_blocks_turbine_with_stale_forecast(self) -> None:
        svc = CrewWindowMatcherService(ruleset=_ruleset())
        seg = _match_segment()
        overlay = build_overlay({"WTG-A04": _measurement("M-1", "WTG-A04", 15.3, 1.0)})
        req = CrewDispatchRequest("R1", "SUB-NORTH", 11.0, 4.5, 1.0, 2000)
        out = svc.match_single(seg, req, enable_cache=False, sea_state=overlay)
        # WTG-A04 forecast 9.5 m/s is stale-safe, but measured gust 15.3 > 14.5 blocks it.
        self.assertEqual([c.turbine_id for c in out.candidates], ["WTG-W1"])
        self.assertEqual(out.safety_note, "SEA_STATE_BLOCKED:WTG-A04")

    def test_measured_wave_limit_breach_blocks_at_entry(self) -> None:
        svc = CrewWindowMatcherService(ruleset=_ruleset())
        seg = _match_segment()
        overlay = build_overlay({"WTG-A04": _measurement("M-1", "WTG-A04", 9.0, 2.2)})
        req = CrewDispatchRequest("R1", "SUB-NORTH", 11.0, 4.5, 1.0, 2000)
        out = svc.match_single(seg, req, enable_cache=False, sea_state=overlay)
        # Measured wave 2.2 m exceeds WTG-A04's own 2.1 m limit even under the floor.
        self.assertEqual([c.turbine_id for c in out.candidates], ["WTG-W1"])

    def test_global_wave_floor_blocks_request_at_entry(self) -> None:
        svc = CrewWindowMatcherService(ruleset=_ruleset())
        seg = _match_segment()
        # WTG-W1 is certified to 3.0 m, but the global floor is 2.4 m.
        rough = CrewDispatchRequest("R-ROUGH", "SUB-NORTH", 11.0, 4.5, 2.6, 2000)
        out_rough = svc.match_single(seg, rough, enable_cache=False)
        self.assertEqual(out_rough.outcome_code, "NO_SAFE_WINDOW")
        self.assertTrue(out_rough.safety_note.startswith("GLOBAL_WAVE_FLOOR_BREACH"))

        calm = CrewDispatchRequest("R-CALM", "SUB-NORTH", 11.0, 4.5, 2.0, 2000)
        out_calm = svc.match_single(seg, calm, enable_cache=False)
        self.assertEqual(out_calm.outcome_code, "MATCHED")
        self.assertIn("WTG-W1", [c.turbine_id for c in out_calm.candidates])

    def test_wave_floor_clamps_per_turbine_limit_in_filter(self) -> None:
        seg = _match_segment()
        flt = VesselMatchFilter("SUB-NORTH", 11.0, 4.5, 2.6, 2000)
        without_floor = filter_feasible_turbines(seg, flt, (4.0, 8.0, 15.0))
        self.assertIn("WTG-W1", [p.turbine_id for p in without_floor])
        with_floor = filter_feasible_turbines(seg, flt, (4.0, 8.0, 15.0), max_safe_wave_m=2.4)
        self.assertNotIn("WTG-W1", [p.turbine_id for p in with_floor])

    def test_overlay_change_invalidates_memo(self) -> None:
        svc = CrewWindowMatcherService(ruleset=_ruleset())
        seg = _match_segment()
        req = CrewDispatchRequest("R1", "SUB-NORTH", 11.0, 4.5, 1.0, 2000)
        empty_overlay = build_overlay({})
        o1 = svc.match_single(seg, req, enable_cache=True, sea_state=empty_overlay)
        o1_hit = svc.match_single(seg, req, enable_cache=True, sea_state=empty_overlay)
        self.assertFalse(o1.served_from_cache)
        self.assertTrue(o1_hit.served_from_cache)

        overlay = build_overlay({"WTG-A04": _measurement("M-1", "WTG-A04", 15.3, 1.0)})
        o2 = svc.match_single(seg, req, enable_cache=True, sea_state=overlay)
        self.assertFalse(o2.served_from_cache)
        self.assertNotIn("WTG-A04", [c.turbine_id for c in o2.candidates])

    def test_batch_invariance_with_sea_state(self) -> None:
        svc = CrewWindowMatcherService(ruleset=_ruleset())
        seg = _match_segment()
        overlay = build_overlay({"WTG-A04": _measurement("M-1", "WTG-A04", 15.3, 1.0)})
        reqs = [
            CrewDispatchRequest("R1", "SUB-NORTH", 11.0, 4.5, 1.0, 2000),
            CrewDispatchRequest("R2", "SUB-NORTH", 11.0, 4.5, 1.2, 3000),
        ]
        singles = [svc.match_single(seg, r, enable_cache=False, sea_state=overlay) for r in reqs]
        batched = svc.match_batch(seg, reqs, enable_cache=False, sea_state=overlay)
        for s_out, b_out in zip(singles, batched):
            self.assertEqual(s_out.safety_note, b_out.safety_note)
            self.assertEqual(
                [c.turbine_id for c in s_out.candidates],
                [c.turbine_id for c in b_out.candidates],
            )
            for sc, bc in zip(s_out.candidates, b_out.candidates):
                self.assertLess(abs(sc.utility_score - bc.utility_score), 1e-9)


def _storm_segment() -> BladeInvertedSegment:
    t1 = TurbineSlotPosting("WTG-F1", "SUB-NORTH", "V236", 15.0, 2, 4.0, 2.1, 12.0, 1000, 6000, ("crane",), 1)
    t2 = TurbineSlotPosting("WTG-M1", "SUB-NORTH", "SG11", 11.0, 2, 3.5, 1.9, 9.0, 1000, 6000, ("ctv",), 2)
    t3 = TurbineSlotPosting("WTG-S1", "SUB-NORTH", "MYSE", 8.0, 1, 3.0, 2.3, 8.0, 1000, 6000, ("ctv",), 3)
    return BladeInvertedSegment(
        seg_name="seg-storm",
        epoch_label="ep-1",
        snapshot_hash="h0",
        entries={"WTG-F1": t1, "WTG-M1": t2, "WTG-S1": t3},
        cluster_postings={"SUB-NORTH": ("WTG-F1", "WTG-M1", "WTG-S1")},
        mw_tier_postings={1: ("WTG-S1",), 2: ("WTG-F1", "WTG-M1")},
        capability_postings={"crane": ("WTG-F1",), "ctv": ("WTG-M1", "WTG-S1")},
        evicted_ids=frozenset(),
        aggregate_mw=34.0,
        segment_checksum="chk0",
    )


class TestStormAdjudication(unittest.TestCase):
    def _wire(self, tmp: str) -> tuple[WindSnapshotRouterService, StormRevokeEngineService, GustTombstoneMgrService]:
        vault = WindSqliteVault(Path(tmp) / "storm.db")
        rules = _ruleset()
        router = WindSnapshotRouterService(vault=vault, ruleset=rules, epoch_dir=Path(tmp) / "ep")
        evict = GustTombstoneMgrService(vault=vault, ruleset=rules)
        storm = StormRevokeEngineService(vault=vault, router=router, eviction_mgr=evict, ruleset=rules)
        return router, storm, evict

    def test_scoped_eviction_spares_sheltered_turbine(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            router, storm, _ = self._wire(tmp)
            seg = _storm_segment()
            p1 = router.promote_snapshot("ep-1", seg, [], 1000, 8000, 1000)
            overlay = build_overlay(
                {
                    "WTG-M1": _measurement("M-1", "WTG-M1", 13.5, 1.0),
                    "WTG-S1": _measurement("M-2", "WTG-S1", 9.0, 1.0),
                }
            )
            new_seg, manifest = storm.revoke_on_gale_warning(
                seg,
                GaleRevokeCommand("GALE-SCOPE", "SQUALL", ("SUB-NORTH",), 11.0, 1500, p1.lock_version),
                valid_from=1500,
                valid_until=8000,
                sea_state=overlay,
            )
            # Neither whole-cluster sealing nor forecast-only revocation:
            # WTG-F1 falls by forecast, WTG-M1 by measured gust, sheltered WTG-S1 stays.
            self.assertEqual(manifest.revoked_turbines, ("WTG-F1", "WTG-M1"))
            self.assertIn("WTG-S1", new_seg.entries)
            basis = {b.turbine_id: b for b in manifest.revocation_basis}
            self.assertEqual(basis["WTG-F1"].basis_code, "FORECAST_WIND_EXCEEDED")
            self.assertEqual(basis["WTG-M1"].basis_code, "MEASURED_GUST_EXCEEDED")
            self.assertEqual(basis["WTG-M1"].evidence_record_id, "M-1")
            self.assertIn("stored_forecast_wind_ms=9.0", basis["WTG-M1"].detail)

    def test_measured_wave_floor_breach_drives_eviction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            router, storm, _ = self._wire(tmp)
            seg = _storm_segment()
            p1 = router.promote_snapshot("ep-1", seg, [], 1000, 8000, 1000)
            overlay = build_overlay({"WTG-S1": _measurement("M-9", "WTG-S1", 8.0, 2.7)})
            _, manifest = storm.revoke_on_gale_warning(
                seg,
                GaleRevokeCommand("GALE-WAVE", "SQUALL", ("SUB-NORTH",), 20.0, 1500, p1.lock_version),
                valid_from=1500,
                valid_until=8000,
                sea_state=overlay,
            )
            # Threshold 20 m/s spares every forecast, but measured wave 2.7 > 2.4 floor.
            self.assertEqual(manifest.revoked_turbines, ("WTG-S1",))
            self.assertEqual(manifest.revocation_basis[0].basis_code, "MEASURED_WAVE_FLOOR_BREACH")

    def test_manifest_basis_persisted_in_vault(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            router, storm, _ = self._wire(tmp)
            seg = _storm_segment()
            p1 = router.promote_snapshot("ep-1", seg, [], 1000, 8000, 1000)
            overlay = build_overlay({"WTG-M1": _measurement("M-1", "WTG-M1", 13.5, 1.0)})
            _, manifest = storm.revoke_on_gale_warning(
                seg,
                GaleRevokeCommand("GALE-PERSIST", "SQUALL", ("SUB-NORTH",), 11.0, 1500, p1.lock_version),
                valid_from=1500,
                valid_until=8000,
                sea_state=overlay,
            )
            saved = storm.list_manifests()
            self.assertEqual(len(saved), 1)
            row = saved[0]
            self.assertEqual(row["alert_id"], "GALE-PERSIST")
            self.assertEqual(row["lock_version"], manifest.lock_version)
            self.assertEqual(row["sea_state_fingerprint"], overlay.fingerprint)
            saved_basis = {b["turbine_id"]: b for b in row["revocation_basis"]}
            self.assertEqual(saved_basis["WTG-M1"]["basis_code"], "MEASURED_GUST_EXCEEDED")

    def test_cas_reject_leaves_no_residual_eviction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            router, storm, evict = self._wire(tmp)
            seg = _storm_segment()
            router.promote_snapshot("ep-1", seg, [], 1000, 8000, 1000)
            overlay = build_overlay({"WTG-M1": _measurement("M-1", "WTG-M1", 13.5, 1.0)})
            with self.assertRaises(EpochCasMismatch):
                storm.revoke_on_gale_warning(
                    seg,
                    GaleRevokeCommand("GALE-STALE", "SQUALL", ("SUB-NORTH",), 11.0, 1500, expected_lock_version=9),
                    valid_from=1500,
                    valid_until=8000,
                    sea_state=overlay,
                )
            # The rejected revoke persisted nothing: no tombstones, no epoch, no manifest.
            self.assertEqual(evict.fetch_evictions(), [])
            self.assertEqual(len(router.all_epochs()), 1)
            self.assertEqual(storm.list_manifests(), [])

    def test_retry_same_alert_replays_manifest_without_duplicates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            router, storm, evict = self._wire(tmp)
            seg = _storm_segment()
            p1 = router.promote_snapshot("ep-1", seg, [], 1000, 8000, 1000)
            overlay = build_overlay({"WTG-M1": _measurement("M-1", "WTG-M1", 13.5, 1.0)})
            cmd = GaleRevokeCommand("GALE-RETRY", "SQUALL", ("SUB-NORTH",), 11.0, 1500, p1.lock_version)
            _, first = storm.revoke_on_gale_warning(seg, cmd, valid_from=1500, valid_until=8000, sea_state=overlay)
            epochs_first = len(router.all_epochs())
            evictions_first = len(evict.fetch_evictions())

            # Identical retry (e.g. after a lost response) replays the committed manifest.
            _, replay = storm.revoke_on_gale_warning(seg, cmd, valid_from=1500, valid_until=8000, sea_state=overlay)
            self.assertEqual(replay.manifest_id, first.manifest_id)
            self.assertEqual(replay.lock_version, first.lock_version)
            self.assertEqual(replay.revoked_turbines, first.revoked_turbines)
            self.assertEqual(len(router.all_epochs()), epochs_first)
            self.assertEqual(len(storm.list_manifests()), 1)
            self.assertEqual(len(evict.fetch_evictions()), evictions_first)

    def test_conflicting_alert_id_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            router, storm, _ = self._wire(tmp)
            seg = _storm_segment()
            p1 = router.promote_snapshot("ep-1", seg, [], 1000, 8000, 1000)
            storm.revoke_on_gale_warning(
                seg,
                GaleRevokeCommand("GALE-DUP", "SQUALL", ("SUB-NORTH",), 11.0, 1500, p1.lock_version),
                valid_from=1500,
                valid_until=8000,
            )
            head = router.active_head()
            with self.assertRaises(WindVaultException) as ctx:
                storm.revoke_on_gale_warning(
                    seg,
                    GaleRevokeCommand("GALE-DUP", "SQUALL", ("SUB-NORTH",), 9.0, 1500, head["lock_version"]),
                    valid_from=1500,
                    valid_until=8000,
                )
            self.assertEqual(ctx.exception.err_code, "ALERT_ID_CONFLICT")


class TestCoordinatorSeaStateFlow(unittest.TestCase):
    def test_end_to_end_measured_revoke_and_parity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            coord = OffshoreWindCoordinator(vault_db_path=Path(tmp) / "wind.db", epoch_dir=Path(tmp) / "ep")
            feed_doc = coord.read_sample("offshore_slot_feed.json")
            req_doc = coord.read_sample("crew_vessel_requests.json")
            sea_doc = coord.read_sample("sea_state_records.json")
            cutoff = int(feed_doc["bulletin_cutoff_ts"])

            _, promo1, _ = coord.ingest_and_promote(
                raw_slots=feed_doc["slots"],
                bulletin_cutoff_ts=cutoff,
                epoch_label="sea-e2e-ep1",
                valid_from=cutoff,
                valid_until=cutoff + 28800,
            )
            out1 = coord.dispatch_crews(req_doc["requests"], enable_cache=True)
            self.assertEqual([c.turbine_id for c in out1[0].candidates], ["WTG-A04"])

            sea_rep = coord.ingest_sea_state(sea_doc["records"])
            self.assertEqual(len(sea_rep.accepted), 4)

            # Matching entry now honors the late measured record: WTG-A04 is blocked
            # even though its stored forecast still reads 9.8 m/s.
            out2 = coord.dispatch_crews(req_doc["requests"], enable_cache=True)
            self.assertEqual(out2[0].outcome_code, "NO_SAFE_WINDOW")
            self.assertEqual(out2[0].safety_note, "SEA_STATE_BLOCKED:WTG-A04")
            self.assertFalse(out2[0].served_from_cache)

            manifest = coord.revoke_storm_alert(
                alert_id="E2E-MEASURED-GALE",
                alert_reason="MEASURED_SQUALL",
                target_clusters=["SUB-NORTH"],
                gust_threshold_ms=10.5,
                issued_ts=cutoff + 1600,
                expected_lock_version=promo1.lock_version,
                valid_from=cutoff + 1600,
                valid_until=cutoff + 28800,
            )
            self.assertEqual(manifest.revoked_turbines, ("WTG-A04", "WTG-A09"))
            basis = {b.turbine_id: b for b in manifest.revocation_basis}
            self.assertEqual(basis["WTG-A04"].basis_code, "MEASURED_GUST_EXCEEDED")
            self.assertEqual(basis["WTG-A04"].evidence_record_id, "MSR-9101")
            # WTG-A09 violates on both channels; measured evidence leads the basis.
            self.assertEqual(basis["WTG-A09"].basis_code, "MEASURED_GUST_EXCEEDED")
            self.assertIn("measured_gust_ms=12.6", basis["WTG-A09"].detail)
            self.assertIn("stored_forecast_wind_ms=11.2>=gust_threshold_ms=10.5", basis["WTG-A09"].detail)

            out3 = coord.dispatch_crews(req_doc["requests"], enable_cache=True)
            parity = coord.run_parity_check(out3, checked_ts=cutoff + 1700)
            self.assertTrue(parity.consistent)

            # Idempotent retry through the coordinator replays without duplicates.
            retry = coord.revoke_storm_alert(
                alert_id="E2E-MEASURED-GALE",
                alert_reason="MEASURED_SQUALL",
                target_clusters=["SUB-NORTH"],
                gust_threshold_ms=10.5,
                issued_ts=cutoff + 1600,
                expected_lock_version=manifest.lock_version,
                valid_from=cutoff + 1600,
                valid_until=cutoff + 28800,
            )
            self.assertEqual(retry.manifest_id, manifest.manifest_id)
            self.assertEqual(len(coord.storm_svc.list_manifests()), 1)

    def test_http_sea_state_ingest_then_match_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            srv = spawn_wind_server(
                bind="127.0.0.1",
                port=0,
                vault_db_path=Path(tmp) / "srv.db",
                epoch_dir=Path(tmp) / "epochs",
            )
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                def call_api(path: str, payload: dict) -> tuple[int, dict]:
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}{path}",
                        data=json.dumps(payload).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=3) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))

                feed_doc = OffshoreWindCoordinator.read_sample("offshore_slot_feed.json")
                req_doc = OffshoreWindCoordinator.read_sample("crew_vessel_requests.json")
                sea_doc = OffshoreWindCoordinator.read_sample("sea_state_records.json")

                st, promo = call_api(
                    "/wind/epoch/promote",
                    {
                        "slots": feed_doc["slots"],
                        "bulletin_cutoff_ts": feed_doc["bulletin_cutoff_ts"],
                        "epoch_label": "http-sea-ep1",
                    },
                )
                self.assertEqual(st, 200)
                st, matched1 = call_api("/wind/crews/match", {"requests": req_doc["requests"]})
                self.assertEqual(
                    [c["turbine_id"] for c in matched1["outcomes"][0]["candidates"]],
                    ["WTG-A04"],
                )

                st, sea = call_api("/wind/sea-state/ingest", {"records": sea_doc["records"]})
                self.assertEqual(st, 200)
                self.assertEqual(sea["accepted"], 4)
                self.assertTrue(sea["overlay_fingerprint"].startswith("sea:"))

                st, matched2 = call_api("/wind/crews/match", {"requests": req_doc["requests"]})
                self.assertEqual(st, 200)
                north = matched2["outcomes"][0]
                self.assertEqual(north["outcome_code"], "NO_SAFE_WINDOW")
                self.assertEqual(north["safety_note"], "SEA_STATE_BLOCKED:WTG-A04")
                east = matched2["outcomes"][1]
                self.assertEqual(east["outcome_code"], "MATCHED")
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
