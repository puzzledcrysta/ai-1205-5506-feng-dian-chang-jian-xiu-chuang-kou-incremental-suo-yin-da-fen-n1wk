"""Standard-library HTTP JSON server for wind_turbine_index."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from wind_turbine_index import OffshoreWindCoordinator
from wind_turbine_index.core import WindVaultException

ROUTE_METHOD_MAP: dict[tuple[str, str], str] = {
    ("GET", "/healthz"): "_route_healthz",
    ("GET", "/routes"): "_route_catalog",
    ("POST", "/wind/slots/ingest"): "_route_ingest_slots",
    ("POST", "/wind/sea-state/ingest"): "_route_ingest_sea_state",
    ("POST", "/wind/epoch/promote"): "_route_promote_epoch",
    ("POST", "/wind/gale/revoke"): "_route_revoke_gale",
    ("POST", "/wind/crews/match"): "_route_match_crews",
    ("POST", "/wind/tombstones/purge"): "_route_purge_tombstones",
    ("GET", "/wind/parity/report"): "_route_parity_report",
}


class WindServiceRegistry:
    """Holds shared OffshoreWindCoordinator and cached outcome list for HTTP handlers."""

    def __init__(self, coordinator: OffshoreWindCoordinator) -> None:
        self.coordinator = coordinator
        self.recent_outcomes = []


def build_wind_handler(registry: WindServiceRegistry) -> type[BaseHTTPRequestHandler]:
    class WindHttpHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _respond(self, status_code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _parse_json(self) -> dict[str, Any]:
            size = int(self.headers.get("Content-Length", "0"))
            if size <= 0:
                return {}
            body = self.rfile.read(size)
            return json.loads(body.decode("utf-8")) if body else {}

        def _handle(self, verb: str) -> None:
            clean_path = self.path.split("?", 1)[0]
            handler_name = ROUTE_METHOD_MAP.get((verb, clean_path))
            if handler_name is None:
                self._respond(HTTPStatus.NOT_FOUND, {"code": "UNKNOWN_ROUTE", "path": clean_path})
                return
            try:
                status, data = getattr(self, handler_name)()
                self._respond(status, data)
            except WindVaultException as exc:
                code = HTTPStatus.CONFLICT if "LOCK" in exc.err_code or "COLLISION" in exc.err_code else HTTPStatus.BAD_REQUEST
                self._respond(code, {"code": exc.err_code, "detail": exc.detail})
            except (KeyError, ValueError, json.JSONDecodeError) as exc:
                self._respond(HTTPStatus.BAD_REQUEST, {"code": "MALFORMED_INPUT", "detail": str(exc)})

        def do_GET(self) -> None:  # noqa: N802
            self._handle("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._handle("POST")

        def _route_healthz(self) -> tuple[int, dict[str, Any]]:
            return HTTPStatus.OK, {
                "ok": True,
                "component": "wind_turbine_index",
                "head": registry.coordinator.router_svc.active_head(),
            }

        def _route_catalog(self) -> tuple[int, dict[str, Any]]:
            return HTTPStatus.OK, {
                "endpoints": [{"method": m, "path": p} for (m, p) in sorted(ROUTE_METHOD_MAP)],
            }

        def _route_ingest_slots(self) -> tuple[int, dict[str, Any]]:
            req = self._parse_json()
            cutoff = int(req["bulletin_cutoff_ts"])
            rep = registry.coordinator.feed_svc.ingest_raw_feed(
                raw_slots=req["slots"],
                bulletin_cutoff_ts=cutoff,
                raise_on_leakage=bool(req.get("raise_on_leakage", False)),
                save_to_vault=True,
            )
            return HTTPStatus.OK, {
                "valid_count": len(rep.valid_events),
                "rejected": [
                    {"event_seq": n.event_seq, "turbine_id": n.turbine_id, "fault_code": n.fault_code}
                    for n in rep.rejected_notices
                ],
                "feed_fingerprint": rep.feed_fingerprint,
            }

        def _route_ingest_sea_state(self) -> tuple[int, dict[str, Any]]:
            req = self._parse_json()
            rep = registry.coordinator.ingest_sea_state(req.get("records", []))
            return HTTPStatus.OK, {
                "accepted": len(rep.accepted),
                "rejected": [
                    {"record_id": n.record_id, "turbine_id": n.turbine_id, "fault_code": n.fault_code}
                    for n in rep.rejected
                ],
                "duplicate_record_ids": list(rep.duplicate_record_ids),
                "overlay_fingerprint": rep.overlay_fingerprint,
            }

        def _route_promote_epoch(self) -> tuple[int, dict[str, Any]]:
            req = self._parse_json()
            cutoff = int(req["bulletin_cutoff_ts"])
            feed, promo, evict = registry.coordinator.ingest_and_promote(
                raw_slots=req["slots"],
                bulletin_cutoff_ts=cutoff,
                epoch_label=str(req["epoch_label"]),
                valid_from=int(req.get("valid_from", cutoff)),
                valid_until=int(req.get("valid_until", cutoff + 28800)),
                expected_lock_version=req.get("expected_lock_version"),
                raise_on_leakage=bool(req.get("raise_on_leakage", False)),
            )
            return HTTPStatus.OK, {
                "valid_slots": len(feed.valid_events),
                "epoch": promo.epoch.as_dict(),
                "lock_version": promo.lock_version,
                "evicted_turbines": list(evict.evicted_turbines),
            }

        def _route_revoke_gale(self) -> tuple[int, dict[str, Any]]:
            req = self._parse_json()
            issued_ts = int(req["issued_ts"])
            manifest = registry.coordinator.revoke_storm_alert(
                alert_id=str(req["alert_id"]),
                alert_reason=str(req["alert_reason"]),
                target_clusters=list(req["target_clusters"]),
                gust_threshold_ms=float(req["gust_threshold_ms"]),
                issued_ts=issued_ts,
                expected_lock_version=int(req["expected_lock_version"]),
                valid_from=int(req.get("valid_from", issued_ts)),
                valid_until=int(req.get("valid_until", issued_ts + 28800)),
                revert_only=bool(req.get("revert_only", False)),
            )
            return HTTPStatus.OK, {"manifest": manifest.as_dict()}

        def _route_match_crews(self) -> tuple[int, dict[str, Any]]:
            req = self._parse_json()
            items = req.get("requests") or [req]
            outcomes = registry.coordinator.dispatch_crews(items, enable_cache=bool(req.get("enable_cache", True)))
            registry.recent_outcomes = outcomes
            return HTTPStatus.OK, {"outcomes": [o.as_dict() for o in outcomes]}

        def _route_purge_tombstones(self) -> tuple[int, dict[str, Any]]:
            seg = registry.coordinator.online_segment
            if seg is None:
                raise WindVaultException("NO_ONLINE_SEGMENT", "promote an epoch first")
            purged_seg, outcome = registry.coordinator.eviction_svc.purge_segment(seg, force_purge=True)
            return HTTPStatus.OK, {
                "seg_name": purged_seg.seg_name,
                "initial_slots": outcome.initial_slots,
                "remaining_slots": outcome.remaining_slots,
                "evicted_turbines": list(outcome.evicted_turbines),
                "remaining_mw": outcome.remaining_mw,
            }

        def _route_parity_report(self) -> tuple[int, dict[str, Any]]:
            head = registry.coordinator.router_svc.active_head()
            ts = int((head or {}).get("lock_version", 1)) * 1000
            report = registry.coordinator.run_parity_check(registry.recent_outcomes, checked_ts=ts)
            return HTTPStatus.OK, {
                "parity": report.as_dict(),
                "epochs": [e.as_dict() for e in registry.coordinator.router_svc.all_epochs()],
            }

    return WindHttpHandler


def spawn_wind_server(
    bind: str = "127.0.0.1",
    port: int = 8000,
    vault_db_path: str | Path | None = None,
    epoch_dir: str | Path | None = None,
) -> ThreadingHTTPServer:
    db_file = vault_db_path or os.environ.get("WIND_VAULT_DB")
    ep_dir = epoch_dir or os.environ.get("WIND_EPOCH_DIR")
    if not db_file:
        scratch = tempfile.mkdtemp(prefix="wind_srv_")
        db_file = str(Path(scratch) / "wind_vault.db")
        ep_dir = ep_dir or str(Path(scratch) / "epochs")
    coord = OffshoreWindCoordinator(vault_db_path=db_file, epoch_dir=ep_dir)
    return ThreadingHTTPServer((bind, port), build_wind_handler(WindServiceRegistry(coord)))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Wind turbine window index HTTP server")
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    parser.add_argument("--vault", default=None)
    parser.add_argument("--epoch-dir", default=None)
    args = parser.parse_args(argv)

    srv = spawn_wind_server(bind=args.bind, port=args.port, vault_db_path=args.vault, epoch_dir=args.epoch_dir)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
