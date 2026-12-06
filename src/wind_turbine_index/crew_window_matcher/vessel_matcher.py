"""Online-rescaled softmax scoring, crew-turbine utility model, and safe IR evaluation."""

from __future__ import annotations

import math

from wind_turbine_index.blade_inverted_seg.contracts import TurbineSlotPosting
from wind_turbine_index.core import WindRulesetConfig
from wind_turbine_index.crew_window_matcher.contracts import (
    CrewDispatchRequest,
    DispatchEvalSummary,
    MatchedTurbineSlot,
)


def online_rescaled_softmax(raw_values: list[float], beta: float = 1.0) -> list[float]:
    """Single-pass running max-and-normalizer online softmax."""
    if not raw_values:
        return []
    scale = max(beta, 1e-6)
    scaled = [v * scale for v in raw_values]
    running_max = -math.inf
    running_sum = 0.0
    for val in scaled:
        if val > running_max:
            if running_max > -math.inf:
                running_sum *= math.exp(max(running_max - val, -745.0))
            running_max = val
            running_sum += 1.0
        else:
            running_sum += math.exp(max(val - running_max, -745.0))
    if running_sum <= 0.0 or not math.isfinite(running_sum):
        return [1.0 / len(scaled)] * len(scaled)
    return [math.exp(max(val - running_max, -745.0)) / running_sum for val in scaled]


def score_turbine_utility(
    slot: TurbineSlotPosting,
    req: CrewDispatchRequest,
    coeffs: dict[str, float],
    wave_floor_m: float | None = None,
) -> float:
    """Deterministic per-slot utility independent of sibling requests."""
    wave_cap = slot.wave_limit_m if wave_floor_m is None else min(slot.wave_limit_m, wave_floor_m)
    wave_margin = max(0.0, (wave_cap - req.observed_wave_m) / max(wave_cap, 0.1))
    span_hours = max(0.0, (slot.window_end - req.dispatch_ts) / 3600.0)
    span_norm = span_hours / (1.0 + span_hours)
    mw_norm = min(1.0, slot.mw_rating / 15.0)

    c_wave = float(coeffs.get("wave_margin", 0.38))
    c_span = float(coeffs.get("window_span", 0.34))
    c_mw = float(coeffs.get("mw_priority", 0.28))
    return round(8.0 * (c_wave * wave_margin + c_span * span_norm + c_mw * mw_norm), 8)


def rank_turbine_matches(
    postings: list[TurbineSlotPosting],
    req: CrewDispatchRequest,
    rules: WindRulesetConfig,
) -> list[MatchedTurbineSlot]:
    if not postings:
        return []
    scored = [
        (p, score_turbine_utility(p, req, rules.utility_coefficients, wave_floor_m=rules.max_safe_wave_m))
        for p in postings
    ]
    scored.sort(key=lambda pair: (-pair[1], -pair[0].mw_rating, pair[0].turbine_id))
    probs = online_rescaled_softmax([s[1] for s in scored], beta=rules.softmax_beta)
    out: list[MatchedTurbineSlot] = []
    for pos, ((slot, util), prob) in enumerate(zip(scored, probs), start=1):
        out.append(
            MatchedTurbineSlot(
                turbine_id=slot.turbine_id,
                blade_model=slot.blade_model,
                mw_rating=slot.mw_rating,
                wave_limit_m=slot.wave_limit_m,
                window_start=slot.window_start,
                window_end=slot.window_end,
                utility_score=util,
                dispatch_prob=round(prob, 8),
                position=pos,
            )
        )
    return out


def compute_safe_dispatch_metrics(
    outcomes: list[tuple[list[MatchedTurbineSlot], tuple[str, ...]]],
    k: int = 5,
) -> DispatchEvalSummary:
    """Evaluate Recall@K, NDCG@K, MRR with empty-hit and empty-label zero-division protection."""
    if not outcomes:
        return DispatchEvalSummary(0.0, 0.0, 0.0, "NO_REQUESTS", 0, 0)

    sum_recall = 0.0
    sum_ndcg = 0.0
    sum_mrr = 0.0
    scored = 0
    zero_hits = 0

    for cands, truth in outcomes:
        truth_set = set(truth)
        if not cands or not truth_set:
            zero_hits += 1
            continue
        scored += 1
        top_k = cands[:k]
        hits = 0
        dcg = 0.0
        rr = 0.0
        for idx, cand in enumerate(top_k, start=1):
            if cand.turbine_id in truth_set:
                hits += 1
                dcg += 1.0 / math.log2(idx + 1.0)
                if rr == 0.0:
                    rr = 1.0 / idx
        ideal_len = min(len(truth_set), k)
        idcg = sum(1.0 / math.log2(i + 1.0) for i in range(1, ideal_len + 1))
        sum_recall += hits / len(truth_set)
        sum_ndcg += (dcg / idcg) if idcg > 0.0 else 0.0
        sum_mrr += rr

    if scored == 0:
        return DispatchEvalSummary(0.0, 0.0, 0.0, "EMPTY_MATCH_OR_TRUTH", zero_hits, 0)

    status = "PARTIAL_EMPTY" if zero_hits > 0 else "OK"
    return DispatchEvalSummary(
        recall_at_k=round(sum_recall / scored, 6),
        ndcg_at_k=round(sum_ndcg / scored, 6),
        mrr=round(sum_mrr / scored, 6),
        diag_status=status,
        zero_hit_count=zero_hits,
        scored_count=scored,
    )
