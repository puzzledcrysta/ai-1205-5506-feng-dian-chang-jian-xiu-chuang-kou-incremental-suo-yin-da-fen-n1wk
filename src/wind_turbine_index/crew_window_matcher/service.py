"""Public service facade for crew-vessel window matching with snapshot_hash cache keys."""

from __future__ import annotations

from wind_turbine_index.blade_inverted_seg.contracts import BladeInvertedSegment, VesselMatchFilter
from wind_turbine_index.blade_inverted_seg.service import BladeInvertedSegService
from wind_turbine_index.core import WindRulesetConfig, load_wind_ruleset
from wind_turbine_index.crew_window_matcher.contracts import (
    CrewDispatchRequest,
    DispatchEvalSummary,
    DispatchMatchOutcome,
)
from wind_turbine_index.crew_window_matcher.vessel_matcher import (
    compute_safe_dispatch_metrics,
    online_rescaled_softmax,
    rank_turbine_matches,
)
from wind_turbine_index.sea_state_feed.contracts import SeaStateOverlay


class CrewWindowMatcherService:
    """Matches technician vessels to offshore turbines with snapshot_hash cache invalidation."""

    def __init__(
        self,
        seg_service: BladeInvertedSegService | None = None,
        ruleset: WindRulesetConfig | None = None,
    ) -> None:
        self._rules = ruleset or load_wind_ruleset()
        self._seg_service = seg_service or BladeInvertedSegService(ruleset=self._rules)
        self._memo: dict[str, DispatchMatchOutcome] = {}
        self._memo_hash: str | None = None
        self._memo_sea_fp: str = ""

    def _sync_memo_epoch(self, snapshot_hash: str, sea_state_fp: str = "") -> None:
        if self._memo_hash != snapshot_hash or self._memo_sea_fp != sea_state_fp:
            self._memo.clear()
            self._memo_hash = snapshot_hash
            self._memo_sea_fp = sea_state_fp

    @staticmethod
    def _build_memo_key(segment: BladeInvertedSegment, req: CrewDispatchRequest, sea_state_fp: str = "") -> str:
        caps = ",".join(sorted(req.required_capabilities))
        return (
            f"{segment.snapshot_hash}:{segment.epoch_label}:{sea_state_fp}:{req.substation_cluster}:"
            f"{req.min_mw_rating}:{req.vessel_max_draft_m}:{req.observed_wave_m}:{req.dispatch_ts}:{caps}"
        )

    def match_single(
        self,
        segment: BladeInvertedSegment,
        req: CrewDispatchRequest,
        enable_cache: bool = True,
        sea_state: SeaStateOverlay | None = None,
    ) -> DispatchMatchOutcome:
        sea_fp = sea_state.fingerprint if sea_state is not None else ""
        self._sync_memo_epoch(segment.snapshot_hash, sea_fp)
        mkey = self._build_memo_key(segment, req, sea_fp)
        if enable_cache and mkey in self._memo:
            cached = self._memo[mkey]
            return DispatchMatchOutcome(
                req_id=req.req_id,
                epoch_label=cached.epoch_label,
                snapshot_hash=cached.snapshot_hash,
                outcome_code=cached.outcome_code,
                served_from_cache=True,
                candidates=cached.candidates,
                safety_note=cached.safety_note,
            )

        wave_floor = self._rules.max_safe_wave_m
        safety_note = ""
        ranked: list = []
        if req.observed_wave_m > wave_floor:
            # Global wave safety floor enforced at the matching entry itself.
            safety_note = (
                f"GLOBAL_WAVE_FLOOR_BREACH:observed_wave_m={req.observed_wave_m}"
                f">max_safe_wave_m={wave_floor}"
            )
        else:
            flt = VesselMatchFilter(
                substation_cluster=req.substation_cluster,
                min_mw_rating=req.min_mw_rating,
                vessel_max_draft_m=req.vessel_max_draft_m,
                observed_wave_m=req.observed_wave_m,
                dispatch_ts=req.dispatch_ts,
                required_capabilities=req.required_capabilities,
            )
            feasible = self._seg_service.search_segment(segment, flt)
            blocked: list[str] = []
            if sea_state is not None and sea_state.record_count > 0:
                kept = []
                for post in feasible:
                    basis = sea_state.find_block(
                        post.turbine_id,
                        wave_limit_m=post.wave_limit_m,
                        max_safe_wind_ms=self._rules.max_safe_wind_ms,
                        max_safe_wave_m=wave_floor,
                    )
                    if basis is not None:
                        blocked.append(post.turbine_id)
                    else:
                        kept.append(post)
                feasible = kept
            ranked = rank_turbine_matches(feasible, req=req, rules=self._rules)
            if blocked:
                safety_note = "SEA_STATE_BLOCKED:" + ",".join(sorted(blocked))

        code = "MATCHED" if ranked else "NO_SAFE_WINDOW"
        outcome = DispatchMatchOutcome(
            req_id=req.req_id,
            epoch_label=segment.epoch_label,
            snapshot_hash=segment.snapshot_hash,
            outcome_code=code,
            served_from_cache=False,
            candidates=tuple(ranked),
            safety_note=safety_note,
        )
        if enable_cache:
            self._memo[mkey] = outcome
        return outcome

    def match_batch(
        self,
        segment: BladeInvertedSegment,
        requests: list[CrewDispatchRequest],
        enable_cache: bool = True,
        sea_state: SeaStateOverlay | None = None,
    ) -> list[DispatchMatchOutcome]:
        """Execute isolated per-request scoring ensuring batch=1 vs batch=N invariance."""
        return [
            self.match_single(segment, req, enable_cache=enable_cache, sea_state=sea_state)
            for req in requests
        ]

    def evaluate_outcomes(
        self,
        outcomes: list[DispatchMatchOutcome],
        requests: list[CrewDispatchRequest],
        k: int = 5,
    ) -> DispatchEvalSummary:
        req_lookup = {r.req_id: r for r in requests}
        pairs = [
            (list(o.candidates), req_lookup[o.req_id].expected_turbines if o.req_id in req_lookup else ())
            for o in outcomes
        ]
        return compute_safe_dispatch_metrics(pairs, k=k)

    def memo_count(self) -> int:
        return len(self._memo)

    @staticmethod
    def online_softmax(values: list[float], beta: float = 1.0) -> list[float]:
        return online_rescaled_softmax(values, beta=beta)
