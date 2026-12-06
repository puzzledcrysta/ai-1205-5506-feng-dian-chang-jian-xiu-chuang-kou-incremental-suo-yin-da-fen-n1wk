"""Unit tests for M5 crew_window_matcher."""

from __future__ import annotations

import decimal
import math
import unittest

from wind_turbine_index.blade_inverted_seg.contracts import BladeInvertedSegment, TurbineSlotPosting
from wind_turbine_index.core import WindRulesetConfig
from wind_turbine_index.crew_window_matcher import CrewDispatchRequest, CrewWindowMatcherService


class TestCrewWindowMatcher(unittest.TestCase):
    def _ruleset(self) -> WindRulesetConfig:
        return WindRulesetConfig(
            ruleset_name="matcher-test",
            mw_rating_tiers=(4.0, 6.0, 8.0, 11.0, 15.0),
            max_safe_wave_m=2.4,
            max_safe_wind_ms=14.5,
            softmax_beta=1.15,
            eviction_ratio_trigger=0.2,
            utility_coefficients={"wave_margin": 0.38, "window_span": 0.34, "mw_priority": 0.28},
        )

    def _segment(self, snap_hash: str = "snap-v1", label: str = "ep1") -> BladeInvertedSegment:
        t1 = TurbineSlotPosting("WTG-A04", "SUB-NORTH", "V236-15MW", 15.0, 4, 4.0, 2.1, 9.5, 1000, 6000, ("jackup_crane",), 1)
        t2 = TurbineSlotPosting("WTG-A09", "SUB-NORTH", "SG-11MW", 11.0, 3, 3.5, 1.9, 10.5, 1000, 5000, ("jackup_crane",), 2)
        t3 = TurbineSlotPosting("WTG-B12", "SUB-EAST", "MYSE-8MW", 8.0, 2, 3.0, 2.3, 8.2, 1000, 6000, ("pitch_hydraulic",), 3)
        return BladeInvertedSegment(
            seg_name="seg-m",
            epoch_label=label,
            snapshot_hash=snap_hash,
            entries={"WTG-A04": t1, "WTG-A09": t2, "WTG-B12": t3},
            cluster_postings={"SUB-NORTH": ("WTG-A04", "WTG-A09"), "SUB-EAST": ("WTG-B12",)},
            mw_tier_postings={4: ("WTG-A04",), 3: ("WTG-A09",), 2: ("WTG-B12",)},
            capability_postings={"jackup_crane": ("WTG-A04", "WTG-A09"), "pitch_hydraulic": ("WTG-B12",)},
            evicted_ids=frozenset(),
            aggregate_mw=34.0,
            segment_checksum="chk",
        )

    def test_online_softmax_stability_against_decimal(self) -> None:
        """Online rescaled softmax on extreme ±450 logits avoids NaN/Inf and matches Decimal < 1e-6."""
        vals = [450.0, 449.2, -450.0, 448.0]
        probs = CrewWindowMatcherService.online_softmax(vals, beta=1.0)
        self.assertTrue(all(math.isfinite(p) for p in probs))
        self.assertAlmostEqual(sum(probs), 1.0, places=6)

        with decimal.localcontext() as ctx:
            ctx.prec = 80
            d_vals = [decimal.Decimal(str(v)) for v in vals]
            mx = max(d_vals)
            exps = [(v - mx).exp() for v in d_vals]
            tot = sum(exps)
            ref = [float(e / tot) for e in exps]

        for got, exp_v in zip(probs, ref):
            self.assertLess(abs(got - exp_v), 1e-6)

    def test_empty_match_safe_metrics(self) -> None:
        """Empty match outcomes and empty ground truth sets return safe zero metrics without ZeroDivisionError."""
        svc = CrewWindowMatcherService(ruleset=self._ruleset())
        seg = self._segment()
        req = CrewDispatchRequest("R-EMPTY", "SUB-WEST", 12.0, 2.0, 3.0, 2000, expected_turbines=())
        outcomes = svc.match_batch(seg, [req])
        self.assertEqual(outcomes[0].outcome_code, "NO_SAFE_WINDOW")
        summary = svc.evaluate_outcomes(outcomes, [req])
        self.assertEqual(summary.diag_status, "EMPTY_MATCH_OR_TRUTH")
        self.assertEqual(summary.ndcg_at_k, 0.0)
        self.assertEqual(summary.recall_at_k, 0.0)

    def test_single_vs_batch_matching_invariance(self) -> None:
        """Single-request matching and mixed-batch matching produce identical utility scores and probabilities."""
        svc = CrewWindowMatcherService(ruleset=self._ruleset())
        seg = self._segment()
        reqs = [
            CrewDispatchRequest("R1", "SUB-NORTH", 8.0, 4.5, 1.4, 2000, ("jackup_crane",)),
            CrewDispatchRequest("R2", "SUB-EAST", 6.0, 3.8, 1.3, 2000, ("pitch_hydraulic",)),
            CrewDispatchRequest("R3", "SUB-WEST", 10.0, 2.0, 3.5, 2000),
        ]
        singles = [svc.match_single(seg, r, enable_cache=False) for r in reqs]
        batched = svc.match_batch(seg, reqs, enable_cache=False)
        for s_out, b_out in zip(singles, batched):
            self.assertEqual(len(s_out.candidates), len(b_out.candidates))
            for sc, bc in zip(s_out.candidates, b_out.candidates):
                self.assertEqual(sc.turbine_id, bc.turbine_id)
                self.assertLess(abs(sc.utility_score - bc.utility_score), 1e-9)
                self.assertLess(abs(sc.dispatch_prob - bc.dispatch_prob), 1e-9)

    def test_snapshot_hash_change_clears_matcher_memo(self) -> None:
        """Promoting a new snapshot_hash invalidates cached crew match outcomes."""
        svc = CrewWindowMatcherService(ruleset=self._ruleset())
        req = CrewDispatchRequest("R1", "SUB-NORTH", 8.0, 4.5, 1.4, 2000)
        seg1 = self._segment(snap_hash="hash-alpha", label="ep1")
        o1 = svc.match_single(seg1, req, enable_cache=True)
        o1_hit = svc.match_single(seg1, req, enable_cache=True)
        self.assertFalse(o1.served_from_cache)
        self.assertTrue(o1_hit.served_from_cache)

        seg2 = self._segment(snap_hash="hash-beta", label="ep2")
        o2 = svc.match_single(seg2, req, enable_cache=True)
        self.assertFalse(o2.served_from_cache)
        self.assertEqual(o2.snapshot_hash, "hash-beta")
        self.assertEqual(svc.memo_count(), 1)

    def test_higher_mw_and_better_wave_margin_ranks_first(self) -> None:
        svc = CrewWindowMatcherService(ruleset=self._ruleset())
        seg = self._segment()
        req = CrewDispatchRequest("R1", "SUB-NORTH", 8.0, 4.5, 1.4, 2000)
        out = svc.match_single(seg, req)
        self.assertEqual(out.candidates[0].turbine_id, "WTG-A04")

    def test_partial_empty_evaluation_status(self) -> None:
        svc = CrewWindowMatcherService(ruleset=self._ruleset())
        seg = self._segment()
        reqs = [
            CrewDispatchRequest("R1", "SUB-NORTH", 8.0, 4.5, 1.4, 2000, expected_turbines=("WTG-A04",)),
            CrewDispatchRequest("R2", "SUB-WEST", 12.0, 2.0, 3.0, 2000, expected_turbines=()),
        ]
        outs = svc.match_batch(seg, reqs)
        summary = svc.evaluate_outcomes(outs, reqs, k=3)
        self.assertEqual(summary.diag_status, "PARTIAL_EMPTY")
        self.assertEqual(summary.zero_hit_count, 1)
        self.assertEqual(summary.scored_count, 1)
        self.assertAlmostEqual(summary.recall_at_k, 1.0, places=6)


if __name__ == "__main__":
    unittest.main()
