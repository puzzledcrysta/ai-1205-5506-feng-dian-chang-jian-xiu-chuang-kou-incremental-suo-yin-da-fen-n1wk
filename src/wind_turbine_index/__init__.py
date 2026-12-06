"""Top-level orchestrator for offshore wind turbine maintenance window indexing."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from wind_turbine_index.blade_inverted_seg import BladeInvertedSegment, BladeInvertedSegService
from wind_turbine_index.core import (
    WindRulesetConfig,
    WindSqliteVault,
    WindVaultException,
    hash_canonical_object,
    load_wind_ruleset,
)
from wind_turbine_index.crew_window_matcher import (
    CrewDispatchRequest,
    CrewWindowMatcherService,
    DispatchMatchOutcome,
)
from wind_turbine_index.gust_tombstone_mgr import EvictionOutcome, GustTombstoneMgrService
from wind_turbine_index.nacelle_slot_feed import FeedIngestionReport, NacelleSlotFeedService
from wind_turbine_index.sea_state_feed import SeaStateFeedService, SeaStateIngestReport
from wind_turbine_index.storm_revoke_engine import (
    GaleRevokeCommand,
    GaleRevokeManifest,
    StormRevokeEngineService,
)
from wind_turbine_index.wind_parity_ledger import WindParityLedgerService, WindParityReport
from wind_turbine_index.wind_snapshot_router import EpochPromotionResult, WindSnapshotRouterService


class OffshoreWindCoordinator:
    """Coordinates marine slot feeds, inverted segments, epoch routing, storm revocations, and parity audits."""

    def __init__(
        self,
        vault_db_path: str | Path,
        epoch_dir: str | Path | None = None,
        rules_path: str | Path | None = None,
    ) -> None:
        self.ruleset: WindRulesetConfig = load_wind_ruleset(rules_path)
        self.vault = WindSqliteVault(vault_db_path)
        self.feed_svc = NacelleSlotFeedService(vault=self.vault)
        self.seg_svc = BladeInvertedSegService(ruleset=self.ruleset)
        self.eviction_svc = GustTombstoneMgrService(vault=self.vault, ruleset=self.ruleset)
        self.router_svc = WindSnapshotRouterService(vault=self.vault, ruleset=self.ruleset, epoch_dir=epoch_dir)
        self.matcher_svc = CrewWindowMatcherService(seg_service=self.seg_svc, ruleset=self.ruleset)
        self.sea_state_svc = SeaStateFeedService(vault=self.vault, ruleset=self.ruleset)
        self.storm_svc = StormRevokeEngineService(
            vault=self.vault,
            router=self.router_svc,
            eviction_mgr=self.eviction_svc,
            ruleset=self.ruleset,
        )
        self.parity_svc = WindParityLedgerService(vault=self.vault, ruleset=self.ruleset)
        self.online_segment: BladeInvertedSegment | None = None
        self.last_feed: FeedIngestionReport | None = None

    def ingest_and_promote(
        self,
        raw_slots: list[dict[str, Any]],
        bulletin_cutoff_ts: int,
        epoch_label: str,
        valid_from: int,
        valid_until: int,
        expected_lock_version: int | None = None,
        raise_on_leakage: bool = False,
    ) -> tuple[FeedIngestionReport, EpochPromotionResult, EvictionOutcome]:
        feed = self.feed_svc.ingest_raw_feed(
            raw_slots=raw_slots,
            bulletin_cutoff_ts=bulletin_cutoff_ts,
            raise_on_leakage=raise_on_leakage,
            save_to_vault=True,
        )
        evictions = self.eviction_svc.register_evictions(feed.active_by_turbine)
        all_evictions = self.eviction_svc.fetch_evictions() or evictions
        evicted_ids = {t.turbine_id for t in all_evictions}

        draft_hash = hash_canonical_object(
            {"epoch": epoch_label, "feed": feed.feed_fingerprint, "evicted": sorted(evicted_ids)}
        )
        raw_seg, _ = self.seg_svc.get_or_build(
            seg_name=f"seg-{epoch_label}",
            epoch_label=epoch_label,
            snapshot_hash=draft_hash,
            active_by_turbine=feed.active_by_turbine,
            evicted_ids=evicted_ids,
        )
        purged_seg, evict_outcome = self.eviction_svc.purge_segment(
            raw_seg, tombstones=all_evictions, force_purge=True
        )
        promo = self.router_svc.promote_snapshot(
            epoch_label=epoch_label,
            segment=purged_seg,
            tombstones=all_evictions,
            valid_from=valid_from,
            valid_until=valid_until,
            committed_ts=bulletin_cutoff_ts,
            expected_lock_version=expected_lock_version,
        )
        committed_seg = BladeInvertedSegment(
            seg_name=purged_seg.seg_name,
            epoch_label=promo.epoch.epoch_label,
            snapshot_hash=promo.epoch.snapshot_hash,
            entries=purged_seg.entries,
            cluster_postings=purged_seg.cluster_postings,
            mw_tier_postings=purged_seg.mw_tier_postings,
            capability_postings=purged_seg.capability_postings,
            evicted_ids=purged_seg.evicted_ids,
            aggregate_mw=purged_seg.aggregate_mw,
            segment_checksum=purged_seg.segment_checksum,
        )
        self.last_feed = feed
        self.online_segment = committed_seg
        return feed, promo, evict_outcome

    def ingest_sea_state(self, raw_records: list[dict[str, Any]]) -> SeaStateIngestReport:
        """Ingest late-arriving measured gust / wave-height records."""
        return self.sea_state_svc.ingest_records(raw_records)

    def dispatch_crews(
        self,
        raw_requests: list[dict[str, Any]],
        enable_cache: bool = True,
    ) -> list[DispatchMatchOutcome]:
        if self.online_segment is None:
            raise WindVaultException("NO_ONLINE_SEGMENT", "promote an epoch before crew matching")
        requests = [
            CrewDispatchRequest(
                req_id=str(r["req_id"]),
                substation_cluster=str(r["substation_cluster"]),
                min_mw_rating=float(r["min_mw_rating"]),
                vessel_max_draft_m=float(r["vessel_max_draft_m"]),
                observed_wave_m=float(r["observed_wave_m"]),
                dispatch_ts=int(r["dispatch_ts"]),
                required_capabilities=tuple(r.get("required_capabilities", ())),
                expected_turbines=tuple(r.get("expected_turbines", ())),
            )
            for r in raw_requests
        ]
        return self.matcher_svc.match_batch(
            self.online_segment,
            requests,
            enable_cache=enable_cache,
            sea_state=self.sea_state_svc.current_overlay(),
        )

    def revoke_storm_alert(
        self,
        alert_id: str,
        alert_reason: str,
        target_clusters: list[str],
        gust_threshold_ms: float,
        issued_ts: int,
        expected_lock_version: int,
        valid_from: int,
        valid_until: int,
        revert_only: bool = False,
    ) -> GaleRevokeManifest:
        if self.online_segment is None:
            raise WindVaultException("NO_ONLINE_SEGMENT", "no online segment to revoke")
        cmd = GaleRevokeCommand(
            alert_id=alert_id,
            alert_reason=alert_reason,
            target_clusters=tuple(target_clusters),
            gust_threshold_ms=gust_threshold_ms,
            issued_ts=issued_ts,
            expected_lock_version=expected_lock_version,
            revert_only=revert_only,
        )
        updated_seg, manifest = self.storm_svc.revoke_on_gale_warning(
            segment=self.online_segment,
            cmd=cmd,
            valid_from=valid_from,
            valid_until=valid_until,
            sea_state=self.sea_state_svc.current_overlay(),
        )
        self.online_segment = updated_seg
        return manifest

    def run_parity_check(
        self,
        match_outcomes: list[DispatchMatchOutcome],
        checked_ts: int,
    ) -> WindParityReport:
        if self.online_segment is None:
            raise WindVaultException("NO_ONLINE_SEGMENT", "no online segment to verify")
        active = self.last_feed.active_by_turbine if self.last_feed else {}
        evicted = {t.turbine_id for t in self.eviction_svc.fetch_evictions()}
        head = self.router_svc.active_head()
        return self.parity_svc.audit_parity(
            active_by_turbine=active,
            segment=self.online_segment,
            evicted_turbines=evicted,
            head_pointer=head,
            match_outcomes=match_outcomes,
            checked_ts=checked_ts,
        )

    @staticmethod
    def read_sample(filename: str) -> dict[str, Any]:
        sample_path = Path(__file__).resolve().parents[2] / "sample_data" / filename
        return json.loads(sample_path.read_text(encoding="utf-8"))


__all__ = ["OffshoreWindCoordinator"]
