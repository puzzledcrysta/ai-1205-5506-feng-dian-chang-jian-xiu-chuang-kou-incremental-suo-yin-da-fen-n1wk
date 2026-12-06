"""Public service facade for storm warning revocation and CAS epoch rollback."""

from __future__ import annotations

from wind_turbine_index.blade_inverted_seg.contracts import BladeInvertedSegment
from wind_turbine_index.core import (
    EpochCasMismatch,
    WindRulesetConfig,
    WindSqliteVault,
    WindVaultException,
    hash_canonical_object,
    load_wind_ruleset,
)
from wind_turbine_index.gust_tombstone_mgr.contracts import GustTombstone
from wind_turbine_index.gust_tombstone_mgr.service import GustTombstoneMgrService
from wind_turbine_index.sea_state_feed.contracts import EvictionBasis, SeaStateOverlay
from wind_turbine_index.storm_revoke_engine.contracts import GaleRevokeCommand, GaleRevokeManifest
from wind_turbine_index.storm_revoke_engine.gale_revoker import (
    adjudicate_revoke_scope,
    make_manifest_id,
)
from wind_turbine_index.wind_snapshot_router.service import WindSnapshotRouterService


def _request_fingerprint(cmd: GaleRevokeCommand, valid_from: int, valid_until: int) -> str:
    """Idempotency fingerprint over the command payload (lock version excluded)."""
    return hash_canonical_object(
        {
            "alert_id": cmd.alert_id,
            "alert_reason": cmd.alert_reason,
            "clusters": sorted({c.strip().upper() for c in cmd.target_clusters if c.strip()}),
            "gust_threshold_ms": cmd.gust_threshold_ms,
            "issued_ts": cmd.issued_ts,
            "revert_only": cmd.revert_only,
            "valid_from": valid_from,
            "valid_until": valid_until,
        }
    )


def _manifest_from_row(row: dict) -> GaleRevokeManifest:
    return GaleRevokeManifest(
        manifest_id=row["manifest_id"],
        alert_id=row["alert_id"],
        source_epoch=row["source_epoch"],
        target_epoch=row["target_epoch"],
        alert_reason=row["alert_reason"],
        revoked_turbines=tuple(row["revoked_turbines"]),
        resulting_hash=row["resulting_hash"],
        lock_version=row["lock_version"],
        issued_ts=row["issued_ts"],
        manifest_file=None,
        revocation_basis=tuple(
            EvictionBasis(
                turbine_id=b["turbine_id"],
                basis_code=b["basis_code"],
                detail=b["detail"],
                evidence_record_id=b.get("evidence_record_id"),
            )
            for b in row["revocation_basis"]
        ),
        sea_state_fingerprint=row["sea_state_fingerprint"],
    )


class StormRevokeEngineService:
    """Revokes unsafe offshore turbine slots on gale warning and updates snapshot pointer."""

    def __init__(
        self,
        vault: WindSqliteVault,
        router: WindSnapshotRouterService,
        eviction_mgr: GustTombstoneMgrService,
        ruleset: WindRulesetConfig | None = None,
    ) -> None:
        self._vault = vault
        self._router = router
        self._eviction_mgr = eviction_mgr
        self._rules = ruleset or load_wind_ruleset()

    def revoke_on_gale_warning(
        self,
        segment: BladeInvertedSegment,
        cmd: GaleRevokeCommand,
        valid_from: int,
        valid_until: int,
        sea_state: SeaStateOverlay | None = None,
    ) -> tuple[BladeInvertedSegment, GaleRevokeManifest]:
        head = self._router.active_head()
        if head is None:
            raise EpochCasMismatch("UNINITIALIZED_HEAD", "no online marine epoch to revoke")
        src_epoch = int(head["epoch_num"])
        overlay = sea_state if sea_state is not None else SeaStateOverlay.empty()

        impacted, basis = adjudicate_revoke_scope(
            segment=segment,
            target_clusters=cmd.target_clusters,
            gust_threshold_ms=cmd.gust_threshold_ms,
            sea_state=overlay,
            max_safe_wave_m=self._rules.max_safe_wave_m,
        )

        # Idempotent retry: the same alert_id replays its committed manifest instead
        # of promoting a duplicate epoch or re-registering duplicate evictions.
        request_fp = _request_fingerprint(cmd, valid_from, valid_until)
        existing = self._vault.find_revoke_manifest_by_alert(cmd.alert_id)
        if existing is not None:
            if existing["request_fingerprint"] != request_fp:
                raise WindVaultException(
                    "ALERT_ID_CONFLICT",
                    f"alert_id={cmd.alert_id} already committed with different parameters",
                )
            return segment, _manifest_from_row(existing)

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
                alert_id=cmd.alert_id,
                lock_version=promo.lock_version,
                revocation_basis=[b.as_dict() for b in basis],
                request_fingerprint=request_fp,
                sea_state_fingerprint=overlay.fingerprint,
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
                revocation_basis=basis,
                sea_state_fingerprint=overlay.fingerprint,
            )

        # Build the new tombstones in memory only. Nothing is persisted before the
        # CAS promotion succeeds, so a rejected revoke leaves no residual eviction.
        basis_by_tid = {b.turbine_id: b for b in basis}
        new_tombstones = [
            GustTombstone(
                turbine_id=tid,
                evicted_seq=segment.entries[tid].event_seq if tid in segment.entries else 0,
                evict_reason=basis_by_tid[tid].basis_code,
                epoch_num=src_epoch,
            )
            for tid in impacted
        ]
        merged: dict[str, GustTombstone] = {t.turbine_id: t for t in self._eviction_mgr.fetch_evictions()}
        merged.update({t.turbine_id: t for t in new_tombstones})
        all_evictions = [merged[k] for k in sorted(merged)]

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
            extra_meta={
                "alert_id": cmd.alert_id,
                "revoked": list(impacted),
                "sea_state_fingerprint": overlay.fingerprint,
            },
        )
        # CAS accepted: persist side effects. INSERT OR REPLACE on turbine_id keeps
        # any later retry duplicate-free.
        self._eviction_mgr.persist_tombstones(new_tombstones)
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
            alert_id=cmd.alert_id,
            lock_version=promo.lock_version,
            revocation_basis=[b.as_dict() for b in basis],
            request_fingerprint=request_fp,
            sea_state_fingerprint=overlay.fingerprint,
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
            revocation_basis=basis,
            sea_state_fingerprint=overlay.fingerprint,
        )

    def list_manifests(self) -> list[dict]:
        return self._vault.load_revoke_manifests()
