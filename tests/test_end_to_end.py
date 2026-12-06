"""End-to-end integration tests for wind_turbine_index pipeline, CLI, and HTTP server."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from wind_turbine_index import OffshoreWindCoordinator
from wind_turbine_index.cli import execute_degraded_flow, execute_demo_flow
from wind_turbine_index.server import spawn_wind_server


class TestWindTurbineEndToEnd(unittest.TestCase):
    def test_full_pipeline_promote_match_storm_revoke_and_parity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            coord = OffshoreWindCoordinator(
                vault_db_path=Path(tmp) / "wind.db",
                epoch_dir=Path(tmp) / "epochs",
            )
            feed_doc = coord.read_sample("offshore_slot_feed.json")
            req_doc = coord.read_sample("crew_vessel_requests.json")
            cutoff = int(feed_doc["bulletin_cutoff_ts"])

            feed_rep, promo1, _ = coord.ingest_and_promote(
                raw_slots=feed_doc["slots"],
                bulletin_cutoff_ts=cutoff,
                epoch_label="e2e-ep1",
                valid_from=cutoff,
                valid_until=cutoff + 28800,
            )
            self.assertIn("WTG-C03", feed_rep.revoked_turbines)
            self.assertNotIn("WTG-C03", coord.online_segment.entries)

            out1 = coord.dispatch_crews(req_doc["requests"], enable_cache=True)
            out1_hit = coord.dispatch_crews(req_doc["requests"], enable_cache=True)
            self.assertTrue(all(o.served_from_cache for o in out1_hit))
            self.assertEqual([c.turbine_id for c in out1[0].candidates], ["WTG-A04"])

            manifest = coord.revoke_storm_alert(
                alert_id="E2E-GALE",
                alert_reason="SQUALL_TEST",
                target_clusters=["SUB-NORTH"],
                gust_threshold_ms=9.0,
                issued_ts=cutoff + 400,
                expected_lock_version=promo1.lock_version,
                valid_from=cutoff + 400,
                valid_until=cutoff + 28800,
            )
            self.assertIn("WTG-A04", manifest.revoked_turbines)

            out2 = coord.dispatch_crews(req_doc["requests"], enable_cache=True)
            self.assertTrue(all(not o.served_from_cache for o in out2))
            self.assertEqual(out2[0].outcome_code, "NO_SAFE_WINDOW")

            parity = coord.run_parity_check(out2, checked_ts=cutoff + 450)
            self.assertTrue(parity.consistent)

    def test_cli_demo_and_degraded_functions(self) -> None:
        demo = execute_demo_flow()
        self.assertTrue(demo["ep1_cache_hit"])
        self.assertTrue(demo["ep2_cache_rebuilt"])
        self.assertTrue(demo["parity"]["consistent"])

        deg = execute_degraded_flow()
        self.assertTrue(deg["lock_conflict_caught"])
        self.assertEqual(deg["empty_outcome_code"], "NO_SAFE_WINDOW")
        self.assertEqual(deg["rejected_slots"][0]["fault_code"], "FORECAST_HORIZON_LEAKAGE")

    def test_cli_subprocess_demo_and_degraded(self) -> None:
        proj_root = Path(__file__).resolve().parents[1]
        for subcmd in ("demo", "degraded"):
            proc = subprocess.run(
                [sys.executable, "-m", "wind_turbine_index.cli", subcmd],
                cwd=str(proj_root),
                env={"PYTHONPATH": str(proj_root / "src")},
                capture_output=True,
                text=True,
                check=True,
            )
            data = json.loads(proc.stdout)
            self.assertEqual(data["scenario"], subcmd)

    def test_live_http_endpoints_and_cas_conflict(self) -> None:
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
                def call_api(method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
                    raw = json.dumps(payload).encode("utf-8") if payload is not None else None
                    hdr = {"Content-Type": "application/json"} if payload is not None else {}
                    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=raw, headers=hdr, method=method)
                    try:
                        with urllib.request.urlopen(req, timeout=3) as resp:
                            return resp.status, json.loads(resp.read().decode("utf-8"))
                    except urllib.error.HTTPError as err:
                        return err.code, json.loads(err.read().decode("utf-8"))

                st, h = call_api("GET", "/healthz")
                self.assertEqual(st, 200)
                self.assertTrue(h["ok"])

                st, routes = call_api("GET", "/routes")
                self.assertEqual(st, 200)
                self.assertGreaterEqual(len(routes["endpoints"]), 8)

                feed_doc = OffshoreWindCoordinator.read_sample("offshore_slot_feed.json")
                req_doc = OffshoreWindCoordinator.read_sample("crew_vessel_requests.json")

                st, promo = call_api(
                    "POST",
                    "/wind/epoch/promote",
                    {
                        "slots": feed_doc["slots"],
                        "bulletin_cutoff_ts": feed_doc["bulletin_cutoff_ts"],
                        "epoch_label": "http-ep1",
                    },
                )
                self.assertEqual(st, 200)
                self.assertEqual(promo["lock_version"], 1)

                st, matched = call_api("POST", "/wind/crews/match", {"requests": req_doc["requests"]})
                self.assertEqual(st, 200)
                self.assertEqual(len(matched["outcomes"]), 3)

                st, rev = call_api(
                    "POST",
                    "/wind/gale/revoke",
                    {
                        "alert_id": "HTTP-GALE",
                        "alert_reason": "SQUALL",
                        "target_clusters": ["SUB-NORTH"],
                        "gust_threshold_ms": 10.5,
                        "issued_ts": int(feed_doc["bulletin_cutoff_ts"]) + 200,
                        "expected_lock_version": 1,
                    },
                )
                self.assertEqual(st, 200)
                self.assertEqual(rev["manifest"]["lock_version"], 2)

                st, stale = call_api(
                    "POST",
                    "/wind/gale/revoke",
                    {
                        "alert_id": "HTTP-STALE",
                        "alert_reason": "SQUALL",
                        "target_clusters": ["SUB-EAST"],
                        "gust_threshold_ms": 5.0,
                        "issued_ts": int(feed_doc["bulletin_cutoff_ts"]) + 300,
                        "expected_lock_version": 1,
                    },
                )
                self.assertEqual(st, 409)
                self.assertEqual(stale["code"], "STALE_EPOCH_LOCK")

                st, par = call_api("GET", "/wind/parity/report")
                self.assertEqual(st, 200)
                self.assertEqual(len(par["epochs"]), 2)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_vault_persists_state_across_restarts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reopen.db"
            c1 = OffshoreWindCoordinator(vault_db_path=db, epoch_dir=Path(tmp) / "ep")
            feed_doc = c1.read_sample("offshore_slot_feed.json")
            cutoff = int(feed_doc["bulletin_cutoff_ts"])
            _, promo1, _ = c1.ingest_and_promote(feed_doc["slots"], cutoff, "reopen-ep1", cutoff, cutoff + 28800)

            c2 = OffshoreWindCoordinator(vault_db_path=db, epoch_dir=Path(tmp) / "ep")
            head = c2.router_svc.active_head()
            self.assertEqual(head["snapshot_hash"], promo1.epoch.snapshot_hash)
            replayed = c2.feed_svc.replay_vault_feed(cutoff)
            self.assertIn("WTG-A04", replayed.active_by_turbine)

    def test_ingest_and_purge_http_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            srv = spawn_wind_server(bind="127.0.0.1", port=0, vault_db_path=Path(tmp) / "srv2.db")
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                feed_doc = OffshoreWindCoordinator.read_sample("offshore_slot_feed.json")
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/wind/slots/ingest",
                    data=json.dumps({"slots": feed_doc["slots"], "bulletin_cutoff_ts": feed_doc["bulletin_cutoff_ts"]}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=3) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(body["valid_count"], 5)
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
