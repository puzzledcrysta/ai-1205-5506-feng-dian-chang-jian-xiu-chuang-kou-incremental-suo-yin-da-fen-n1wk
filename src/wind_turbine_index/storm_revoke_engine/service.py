"""Public service facade for storm warning revocation and CAS epoch rollback."""

from __future__ import annotations

from wind_turbine_index.blade_inverted_seg.contracts import BladeInvertedSegment
from wind_turbine_index.core import EpochCasMismatch, WindSqliteVault
from wind_turbine_index.gust_tombstone_mgr.service import GustTombstoneMgrService
from wind_turbine_index.storm_revoke_engine.contracts import GaleRevokeCommand, GaleRevokeManifest
from wind_turbine_index.storm_revoke_engine.gale_revoker import (
    make_manifest_id,
    select_storm_impacted_turbines,
)
from wind_turbine_index.wind_snapshot_router.service import WindSnapshotRouterService


class StormRevokeEngineService:
    """Revokes unsafe offshore turbine slots on gale warning and updates snapshot pointer."""

    def __init__(
        self,
        vault: WindSqliteVault,
        router: WindSnapshotRouterService,
        eviction_mgr: GustTombstoneMgrService,
    ) -> None:
        self._vault = vault
        self._router = router
        self._eviction_mgr = eviction_mgr

    def revoke_on_gale_warning(
        self,
        segment: BladeInvertedSegment,
        cmd: GaleRevokeCommand,
        valid_from: int,
        valid_until: int,
    ) -> tuple[BladeInvertedSegment, GaleRevokeManifest]:
        head = self._router.active_head()
        if head is None:
            raise EpochCasMismatch("UNINITIALIZED_HEAD", "no online marine epoch to revoke")
        src_epoch = int(head["epoch_num"])

        impacted = select_storm_impacted_turbines(
            segment=segment,
            target_clusters=cmd.target_clusters,
            gust_threshold_ms=cmd.gust_threshold_ms,
        )

        if cmd.revert_only:
            epochs = {e.epoch_num: e for e in self._router.all_epochs()}
            current_meta = epochs.get(src_epoch)
            if current_meta is None or current_meta.prior_epoch_num is None:
                raise EpochCasMismatch("NO_PRIOR_EPOCH", "current epoch has no prior epoch to revert to")
            promo = self._router.rollback_to_epoch(
                target_epoch_num=current_meta.prior_epoch_num,
                expected_lock_version=cmd.expected_lock_version,
                reason=cmd.alert_reason,
                ts=cmd.issued_ts,
            )
            mid = make_manifest_id(cmd.alert_id, src_epoch, promo.epoch.epoch_num, cmd.issued_ts)
            self._vault.save_revoke_manifest(
                manifest_id=mid,
                source_epoch=src_epoch,
                target_epoch=promo.epoch.epoch_num,
                alert_reason=cmd.alert_reason,
                revoked_turbines=list(impacted),
                resulting_hash=promo.epoch.snapshot_hash,
                issued_ts=cmd.issued_ts,
            )
            return segment, GaleRevokeManifest(
                manifest_id=mid,
                alert_id=cmd.alert_id,
                source_epoch=src_epoch,
                target_epoch=promo.epoch.epoch_num,
                alert_reason=cmd.alert_reason,
                revoked_turbines=impacted,
                resulting_hash=promo.epoch.snapshot_hash,
                lock_version=promo.lock_version,
                issued_ts=cmd.issued_ts,
                manifest_file=promo.manifest_file,
            )

        self._eviction_mgr.register_evictions(
            active_by_turbine={},
            explicit_revokes=set(impacted),
            reason_label=cmd.alert_reason,
            epoch_num=src_epoch,
        )
        all_evictions = self._eviction_mgr.fetch_evictions()
        purged_seg, _ = self._eviction_mgr.purge_segment(segment, tombstones=all_evictions, force_purge=True)
        new_label = f"{segment.epoch_label}-gale-{cmd.issued_ts}"
        promo = self._router.promote_snapshot(
            epoch_label=new_label,
            segment=purged_seg,
            tombstones=all_evictions,
            valid_from=valid_from,
            valid_until=valid_until,
            committed_ts=cmd.issued_ts,
            expected_lock_version=cmd.expected_lock_version,
            extra_meta={"alert_id": cmd.alert_id, "revoked": list(impacted)},
        )
        updated_seg = BladeInvertedSegment(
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
        mid = make_manifest_id(cmd.alert_id, src_epoch, promo.epoch.epoch_num, cmd.issued_ts)
        self._vault.save_revoke_manifest(
            manifest_id=mid,
            source_epoch=src_epoch,
            target_epoch=promo.epoch.epoch_num,
            alert_reason=cmd.alert_reason,
            revoked_turbines=list(impacted),
            resulting_hash=promo.epoch.snapshot_hash,
            issued_ts=cmd.issued_ts,
        )
        return updated_seg, GaleRevokeManifest(
            manifest_id=mid,
            alert_id=cmd.alert_id,
            source_epoch=src_epoch,
            target_epoch=promo.epoch.epoch_num,
            alert_reason=cmd.alert_reason,
            revoked_turbines=impacted,
            resulting_hash=promo.epoch.snapshot_hash,
            lock_version=promo.lock_version,
            issued_ts=cmd.issued_ts,
            manifest_file=promo.manifest_file,
        )

    def list_manifests(self) -> list[dict]:
        return self._vault.load_revoke_manifests()
