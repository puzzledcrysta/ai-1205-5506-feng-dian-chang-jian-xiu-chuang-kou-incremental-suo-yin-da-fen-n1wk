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

    def _sync_memo_epoch(self, snapshot_hash: str) -> None:
        if self._memo_hash != snapshot_hash:
            self._memo.clear()
            self._memo_hash = snapshot_hash

    @staticmethod
    def _build_memo_key(segment: BladeInvertedSegment, req: CrewDispatchRequest) -> str:
        caps = ",".join(sorted(req.required_capabilities))
        return (
            f"{segment.snapshot_hash}:{segment.epoch_label}:{req.substation_cluster}:"
            f"{req.min_mw_rating}:{req.vessel_max_draft_m}:{req.observed_wave_m}:{req.dispatch_ts}:{caps}"
        )

    def match_single(
        self,
        segment: BladeInvertedSegment,
        req: CrewDispatchRequest,
        enable_cache: bool = True,
    ) -> DispatchMatchOutcome:
        self._sync_memo_epoch(segment.snapshot_hash)
        mkey = self._build_memo_key(segment, req)
        if enable_cache and mkey in self._memo:
            cached = self._memo[mkey]
            return DispatchMatchOutcome(
                req_id=req.req_id,
                epoch_label=cached.epoch_label,
                snapshot_hash=cached.snapshot_hash,
                outcome_code=cached.outcome_code,
                served_from_cache=True,
                candidates=cached.candidates,
            )

        flt = VesselMatchFilter(
            substation_cluster=req.substation_cluster,
            min_mw_rating=req.min_mw_rating,
            vessel_max_draft_m=req.vessel_max_draft_m,
            observed_wave_m=req.observed_wave_m,
            dispatch_ts=req.dispatch_ts,
            required_capabilities=req.required_capabilities,
        )
        feasible = self._seg_service.search_segment(segment, flt)
        ranked = rank_turbine_matches(feasible, req=req, rules=self._rules)
        code = "MATCHED" if ranked else "NO_SAFE_WINDOW"
        outcome = DispatchMatchOutcome(
            req_id=req.req_id,
            epoch_label=segment.epoch_label,
            snapshot_hash=segment.snapshot_hash,
            outcome_code=code,
            served_from_cache=False,
            candidates=tuple(ranked),
        )
        if enable_cache:
            self._memo[mkey] = outcome
        return outcome

    def match_batch(
        self,
        segment: BladeInvertedSegment,
        requests: list[CrewDispatchRequest],
        enable_cache: bool = True,
    ) -> list[DispatchMatchOutcome]:
        """Execute isolated per-request scoring ensuring batch=1 vs batch=N invariance."""
        return [self.match_single(segment, req, enable_cache=enable_cache) for req in requests]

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
