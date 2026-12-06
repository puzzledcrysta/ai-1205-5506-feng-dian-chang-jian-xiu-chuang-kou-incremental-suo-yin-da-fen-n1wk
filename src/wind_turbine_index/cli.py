"""CLI entrypoint for offshore wind turbine maintenance window index."""

from __future__ import annotations

import argparse
import json
import tempfile
from pathlib import Path
from typing import Any

from wind_turbine_index import OffshoreWindCoordinator
from wind_turbine_index.core import WindVaultException
from wind_turbine_index.crew_window_matcher import CrewDispatchRequest


def _open_coordinator(
    vault_path: str | None,
    epoch_dir: str | None,
) -> tuple[OffshoreWindCoordinator, tempfile.TemporaryDirectory[str] | None]:
    if vault_path is not None:
        return OffshoreWindCoordinator(vault_db_path=vault_path, epoch_dir=epoch_dir), None
    tmp = tempfile.TemporaryDirectory(prefix="wind_idx_cli_")
    root = Path(tmp.name)
    return OffshoreWindCoordinator(vault_db_path=root / "wind.db", epoch_dir=root / "epochs"), tmp


def execute_demo_flow(vault_path: str | None = None, epoch_dir: str | None = None) -> dict[str, Any]:
    coord, tmp = _open_coordinator(vault_path, epoch_dir)
    try:
        feed_doc = coord.read_sample("offshore_slot_feed.json")
        req_doc = coord.read_sample("crew_vessel_requests.json")
        gale_doc = coord.read_sample("gale_warning_events.json")

        cutoff = int(feed_doc["bulletin_cutoff_ts"])
        feed_rep, promo1, _ = coord.ingest_and_promote(
            raw_slots=feed_doc["slots"],
            bulletin_cutoff_ts=cutoff,
            epoch_label="north-sea-ep1",
            valid_from=cutoff,
            valid_until=cutoff + 28800,
        )
        out_ep1 = coord.dispatch_crews(req_doc["requests"], enable_cache=True)
        out_ep1_cached = coord.dispatch_crews(req_doc["requests"], enable_cache=True)

        reqs = [
            CrewDispatchRequest(
                req_id=r["req_id"],
                substation_cluster=r["substation_cluster"],
                min_mw_rating=float(r["min_mw_rating"]),
                vessel_max_draft_m=float(r["vessel_max_draft_m"]),
                observed_wave_m=float(r["observed_wave_m"]),
                dispatch_ts=int(r["dispatch_ts"]),
                required_capabilities=tuple(r.get("required_capabilities", ())),
                expected_turbines=tuple(r.get("expected_turbines", ())),
            )
            for r in req_doc["requests"]
        ]
        eval_ep1 = coord.matcher_svc.evaluate_outcomes(out_ep1, reqs, k=5)

        warn = gale_doc["warnings"][0]
        manifest = coord.revoke_storm_alert(
            alert_id=warn["alert_id"],
            alert_reason=warn["alert_reason"],
            target_clusters=warn["target_clusters"],
            gust_threshold_ms=float(warn["gust_threshold_ms"]),
            issued_ts=int(warn["issued_ts"]),
            expected_lock_version=promo1.lock_version,
            valid_from=int(warn["issued_ts"]),
            valid_until=cutoff + 28800,
        )
        out_ep2 = coord.dispatch_crews(req_doc["requests"], enable_cache=True)
        parity = coord.run_parity_check(out_ep2, checked_ts=int(warn["issued_ts"]) + 30)

        # Phase C: late-arriving measured gust/wave records take effect at the
        # matching entry even though the stored forecast has not been updated.
        sea_doc = coord.read_sample("sea_state_records.json")
        sea_rep = coord.ingest_sea_state(sea_doc["records"])
        out_ep3 = coord.dispatch_crews(req_doc["requests"], enable_cache=True)
        floor_probe_out = coord.dispatch_crews(
            [
                {
                    "req_id": "CREW-FLOOR-PROBE",
                    "substation_cluster": "SUB-EAST",
                    "min_mw_rating": 6.0,
                    "vessel_max_draft_m": 3.8,
                    "observed_wave_m": 2.6,
                    "dispatch_ts": cutoff + 8800,
                    "required_capabilities": ["pitch_hydraulic"],
                }
            ],
            enable_cache=False,
        )

        # Phase D: the system adjudicates the sea-sealing eviction scope from
        # measured evidence (stale forecast alone would have kept WTG-A04).
        manifest2 = coord.revoke_storm_alert(
            alert_id="GALE-ALERT-N02",
            alert_reason="MEASURED_SQUALL_ESCALATION",
            target_clusters=["SUB-NORTH"],
            gust_threshold_ms=float(warn["gust_threshold_ms"]),
            issued_ts=cutoff + 1600,
            expected_lock_version=manifest.lock_version,
            valid_from=cutoff + 1600,
            valid_until=cutoff + 28800,
        )
        out_ep4 = coord.dispatch_crews(req_doc["requests"], enable_cache=True)
        parity2 = coord.run_parity_check(out_ep4, checked_ts=cutoff + 1700)

        return {
            "scenario": "demo",
            "valid_slot_count": len(feed_rep.valid_events),
            "revoked_from_feed": list(feed_rep.revoked_turbines),
            "epoch1": promo1.epoch.as_dict(),
            "ep1_cache_hit": all(o.served_from_cache for o in out_ep1_cached),
            "ep1_metrics": {
                "recall_at_k": eval_ep1.recall_at_k,
                "ndcg_at_k": eval_ep1.ndcg_at_k,
                "mrr": eval_ep1.mrr,
                "diag_status": eval_ep1.diag_status,
            },
            "storm_manifest": manifest.as_dict(),
            "ep2_cache_rebuilt": all(not o.served_from_cache for o in out_ep2),
            "ep2_north_candidates": [c.turbine_id for c in out_ep2[0].candidates],
            "parity": parity.as_dict(),
            "sea_state_ingest": {
                "accepted": len(sea_rep.accepted),
                "duplicate_record_ids": list(sea_rep.duplicate_record_ids),
                "overlay_fingerprint": sea_rep.overlay_fingerprint,
            },
            "ep3_notes": {
                o.req_id: {"code": o.outcome_code, "safety_note": o.safety_note} for o in out_ep3
            },
            "floor_probe": {
                "code": floor_probe_out[0].outcome_code,
                "safety_note": floor_probe_out[0].safety_note,
            },
            "storm_manifest_measured": manifest2.as_dict(),
            "ep4_north_candidates": [c.turbine_id for c in out_ep4[0].candidates],
            "parity_final": parity2.as_dict(),
        }
    finally:
        if tmp is not None:
            tmp.cleanup()


def execute_degraded_flow(vault_path: str | None = None, epoch_dir: str | None = None) -> dict[str, Any]:
    coord, tmp = _open_coordinator(vault_path, epoch_dir)
    try:
        feed_doc = coord.read_sample("offshore_slot_feed.json")
        req_doc = coord.read_sample("crew_vessel_requests.json")
        gale_doc = coord.read_sample("gale_warning_events.json")

        cutoff = int(feed_doc["bulletin_cutoff_ts"])
        leak_probe = gale_doc["warnings"][0]["future_forecast_probe"]
        mixed_slots = list(feed_doc["slots"]) + [leak_probe]

        feed_rep, promo, _ = coord.ingest_and_promote(
            raw_slots=mixed_slots,
            bulletin_cutoff_ts=cutoff,
            epoch_label="degraded-ep1",
            valid_from=cutoff,
            valid_until=cutoff + 28800,
            raise_on_leakage=False,
        )

        evictions_pre_conflict = sorted(t.turbine_id for t in coord.eviction_svc.fetch_evictions())
        lock_conflict_caught = False
        lock_conflict_code = ""
        try:
            coord.revoke_storm_alert(
                alert_id="STALE-LOCK",
                alert_reason="STALE_PROBE",
                target_clusters=["SUB-NORTH"],
                gust_threshold_ms=5.0,
                issued_ts=cutoff + 120,
                expected_lock_version=0,
                valid_from=cutoff + 120,
                valid_until=cutoff + 28800,
            )
        except WindVaultException as err:
            lock_conflict_caught = True
            lock_conflict_code = err.err_code

        # A CAS-rejected revoke must not leave residual evictions behind.
        evictions_post_conflict = sorted(t.turbine_id for t in coord.eviction_svc.fetch_evictions())
        no_residue = evictions_pre_conflict == evictions_post_conflict

        # Retry with the correct lock version commits exactly once; an identical
        # retry replays the stored manifest without duplicating epoch/manifest/eviction.
        head = coord.router_svc.active_head()
        retry_kwargs = dict(
            alert_id="DEG-RETRY-GALE",
            alert_reason="SQUALL_RETRY",
            target_clusters=["SUB-NORTH"],
            gust_threshold_ms=10.5,
            issued_ts=cutoff + 600,
            expected_lock_version=head["lock_version"],
            valid_from=cutoff + 600,
            valid_until=cutoff + 28800,
        )
        manifest_first = coord.revoke_storm_alert(**retry_kwargs)
        epochs_after_first = len(coord.router_svc.all_epochs())
        manifests_after_first = len(coord.storm_svc.list_manifests())
        evictions_after_first = len(coord.eviction_svc.fetch_evictions())
        manifest_retry = coord.revoke_storm_alert(**retry_kwargs)

        unreachable = [r for r in req_doc["requests"] if r["req_id"] == "CREW-UNREACHABLE"]
        empty_outcomes = coord.dispatch_crews(unreachable, enable_cache=False)
        empty_eval = coord.matcher_svc.evaluate_outcomes(
            empty_outcomes,
            [
                CrewDispatchRequest(
                    req_id="CREW-UNREACHABLE",
                    substation_cluster="SUB-WEST",
                    min_mw_rating=12.0,
                    vessel_max_draft_m=2.0,
                    observed_wave_m=3.1,
                    dispatch_ts=cutoff + 5200,
                    expected_turbines=(),
                )
            ],
        )

        return {
            "scenario": "degraded",
            "rejected_slots": [
                {"event_seq": n.event_seq, "turbine_id": n.turbine_id, "fault_code": n.fault_code}
                for n in feed_rep.rejected_notices
            ],
            "active_epoch": promo.epoch.as_dict(),
            "lock_conflict_caught": lock_conflict_caught,
            "lock_conflict_code": lock_conflict_code,
            "no_residue_after_cas_reject": no_residue,
            "retry_same_manifest": manifest_retry.manifest_id == manifest_first.manifest_id,
            "retry_no_duplicate_epoch": len(coord.router_svc.all_epochs()) == epochs_after_first,
            "retry_no_duplicate_manifest": len(coord.storm_svc.list_manifests()) == manifests_after_first,
            "retry_no_duplicate_evictions": len(coord.eviction_svc.fetch_evictions()) == evictions_after_first,
            "empty_outcome_code": empty_outcomes[0].outcome_code,
            "empty_eval_status": empty_eval.diag_status,
        }
    finally:
        if tmp is not None:
            tmp.cleanup()


def entrypoint(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="wind-turbine-index", description="Offshore wind window index CLI")
    parser.add_argument("--vault", default=None, help="Path to SQLite WAL vault file")
    parser.add_argument("--epoch-dir", default=None, help="Directory for atomic epoch JSON manifests")
    sub = parser.add_subparsers(dest="subcmd", required=True)

    sub.add_parser("demo", help="Execute full offshore window index, storm revoke, and parity demo")
    sub.add_parser("degraded", help="Execute degraded forecast leakage, stale lock, and empty-match checks")

    p_feed = sub.add_parser("feed-slots", help="Feed offshore maintenance slots JSON")
    p_feed.add_argument("--slots-file", required=True)

    p_sea = sub.add_parser("sea-state", help="Ingest late-arriving measured gust/wave records JSON")
    p_sea.add_argument("--records-file", required=True)

    p_adv = sub.add_parser("advance-epoch", help="Ingest slots and promote a snapshot epoch")
    p_adv.add_argument("--slots-file", required=True)
    p_adv.add_argument("--label", required=True)

    p_match = sub.add_parser("match-crews", help="Match a crew dispatch request against sample or custom slots")
    p_match.add_argument("--slots-file", required=True)
    p_match.add_argument("--cluster", required=True)
    p_match.add_argument("--min-mw", type=float, default=6.0)
    p_match.add_argument("--draft", type=float, default=4.5)
    p_match.add_argument("--wave", type=float, default=1.5)
    p_match.add_argument("--ts", type=int, default=1766005200)

    p_rev = sub.add_parser("revoke-gale", help="Trigger gale revocation on an existing or seeded vault")
    p_rev.add_argument("--alert-id", required=True)
    p_rev.add_argument("--clusters", required=True)
    p_rev.add_argument("--gust-ms", type=float, required=True)
    p_rev.add_argument("--lock-version", type=int, required=True)
    p_rev.add_argument("--issued-ts", type=int, required=True)

    args = parser.parse_args(argv)
    if args.subcmd == "demo":
        out = execute_demo_flow(args.vault, args.epoch_dir)
    elif args.subcmd == "degraded":
        out = execute_degraded_flow(args.vault, args.epoch_dir)
    elif args.subcmd == "feed-slots":
        coord, tmp = _open_coordinator(args.vault, args.epoch_dir)
        try:
            doc = json.loads(Path(args.slots_file).read_text(encoding="utf-8"))
            rep = coord.feed_svc.ingest_raw_feed(doc["slots"], bulletin_cutoff_ts=int(doc["bulletin_cutoff_ts"]))
            out = {
                "valid_events": len(rep.valid_events),
                "revoked_turbines": list(rep.revoked_turbines),
                "feed_fingerprint": rep.feed_fingerprint,
            }
        finally:
            if tmp is not None:
                tmp.cleanup()
    elif args.subcmd == "sea-state":
        coord, tmp = _open_coordinator(args.vault, args.epoch_dir)
        try:
            doc = json.loads(Path(args.records_file).read_text(encoding="utf-8"))
            rep = coord.ingest_sea_state(doc["records"])
            out = {
                "accepted": len(rep.accepted),
                "rejected": [
                    {"record_id": n.record_id, "turbine_id": n.turbine_id, "fault_code": n.fault_code}
                    for n in rep.rejected
                ],
                "duplicate_record_ids": list(rep.duplicate_record_ids),
                "overlay_fingerprint": rep.overlay_fingerprint,
            }
        finally:
            if tmp is not None:
                tmp.cleanup()
    elif args.subcmd == "advance-epoch":
        coord, tmp = _open_coordinator(args.vault, args.epoch_dir)
        try:
            doc = json.loads(Path(args.slots_file).read_text(encoding="utf-8"))
            cutoff = int(doc["bulletin_cutoff_ts"])
            _, promo, evict = coord.ingest_and_promote(
                doc["slots"], cutoff, args.label, cutoff, cutoff + 28800
            )
            out = {
                "epoch": promo.epoch.as_dict(),
                "lock_version": promo.lock_version,
                "evicted": list(evict.evicted_turbines),
            }
        finally:
            if tmp is not None:
                tmp.cleanup()
    elif args.subcmd == "match-crews":
        coord, tmp = _open_coordinator(args.vault, args.epoch_dir)
        try:
            doc = json.loads(Path(args.slots_file).read_text(encoding="utf-8"))
            cutoff = int(doc["bulletin_cutoff_ts"])
            coord.ingest_and_promote(doc["slots"], cutoff, "cli-match-ep", cutoff, cutoff + 28800)
            outcomes = coord.dispatch_crews(
                [
                    {
                        "req_id": "CLI-CREW-1",
                        "substation_cluster": args.cluster,
                        "min_mw_rating": args.min_mw,
                        "vessel_max_draft_m": args.draft,
                        "observed_wave_m": args.wave,
                        "dispatch_ts": args.ts,
                    }
                ]
            )
            out = outcomes[0].as_dict()
        finally:
            if tmp is not None:
                tmp.cleanup()
    else:
        coord, tmp = _open_coordinator(args.vault, args.epoch_dir)
        try:
            doc = coord.read_sample("offshore_slot_feed.json")
            cutoff = int(doc["bulletin_cutoff_ts"])
            if coord.router_svc.active_head() is None:
                coord.ingest_and_promote(doc["slots"], cutoff, "cli-seed-ep", cutoff, cutoff + 28800)
            manifest = coord.revoke_storm_alert(
                alert_id=args.alert_id,
                alert_reason="CLI_GALE_REVOKE",
                target_clusters=[c.strip() for c in args.clusters.split(",") if c.strip()],
                gust_threshold_ms=args.gust_ms,
                issued_ts=args.issued_ts,
                expected_lock_version=args.lock_version,
                valid_from=args.issued_ts,
                valid_until=cutoff + 28800,
            )
            out = manifest.as_dict()
        finally:
            if tmp is not None:
                tmp.cleanup()

    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(entrypoint())
