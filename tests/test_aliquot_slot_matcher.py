"""Unit tests for aliquot_slot_matcher: LogSumExp, RRF/IPS fusion, safe NDCG, and cache invalidation."""

from __future__ import annotations

import math
import sys
import unittest
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from biobank_cryo_index.aliquot_slot_matcher import (
    AliquotMatchQuery,
    AliquotSlotMatcherService,
)
from biobank_cryo_index.biosafety_dual_index import BiosafetyDualIndexService
from biobank_cryo_index.cryo_rack_ingest import ArbitratedRackState
from biobank_cryo_index.dewar_tombstone_map import (
    DewarTombstoneService,
    ThermalExcursionEvent,
)


def _state(
    box_id: str,
    dewar_id: str = "DEWAR-LN2-01",
    free_slots: int = 40,
    tags: tuple[str, ...] = ("pbmc", "oncology"),
    thermal_vec: tuple[float, ...] = (0.95, 0.08, 0.91, 0.94),
) -> ArbitratedRackState:
    return ArbitratedRackState(
        box_id=box_id,
        dewar_id=dewar_id,
        rack_id=f"RACK-{box_id}",
        zone="LN2_VAPOR",
        biosafety_level=2,
        box_format="9x9",
        capacity=81,
        free_slots=free_slots,
        occupied_slots=81 - free_slots,
        reserved_slots=0,
        quarantined_slots=0,
        temp_celsius=-190.5,
        is_quarantined=False,
        status_code="READY",
        specimen_tags=tags,
        thermal_signature=thermal_vec,
        winning_event_id=f"EV-{box_id}",
        winning_rule_id="R_SYNC",
        updated_at_utc="2026-12-05T10:00:00Z",
    )


class TestAliquotSlotMatcher(unittest.TestCase):
    def setUp(self) -> None:
        self.dual = BiosafetyDualIndexService()
        self.tomb = DewarTombstoneService()
        self.matcher = AliquotSlotMatcherService(self.dual, self.tomb)
        self.states = [
            _state("BOX-A", "DEWAR-LN2-01", 45, ("pbmc", "oncology", "trial-brca"), (0.96, 0.07, 0.92, 0.95)),
            _state("BOX-B", "DEWAR-LN2-01", 60, ("pbmc", "biopsy"), (0.70, 0.25, 0.72, 0.75)),
            _state("BOX-C", "DEWAR-LN2-02", 55, ("pbmc", "biopsy", "cohort-ext", "cryo-rack"), (0.95, 0.08, 0.91, 0.94)),
        ]
        self.dual.on_generation_updated(1, "cfg_v1", self.states)
        self.tomb.on_generation_updated(1, "cfg_v1", self.states)

    def test_logsumexp_extreme_logits_matches_decimal_oracle(self) -> None:
        """Stabilized LogSumExp handles +/-800 logits without NaN/Inf and matches Decimal oracle < 1e-6."""
        logits = [-800.0, -12.5, 799.0, 800.0]
        lse = self.matcher.logsumexp(logits)
        probs = self.matcher.calibrate_logits(logits, temperature=1.0)

        # Decimal high-precision oracle
        dec_sum = sum(Decimal(str(x)).exp() for x in logits)
        oracle_lse = float(dec_sum.ln())
        oracle_probs = [float(Decimal(str(x)).exp() / dec_sum) for x in logits]

        self.assertTrue(math.isfinite(lse))
        self.assertLess(abs(lse - oracle_lse), 1e-6)
        self.assertAlmostEqual(sum(probs), 1.0, places=9)
        for p, op in zip(probs, oracle_probs):
            self.assertLess(abs(p - op), 1e-6)

    def test_anti_naive_exp_overflow_counterexample(self) -> None:
        """Naive math.exp(800.0) overflows while stabilized softmax stays finite."""
        with self.assertRaises(OverflowError):
            _ = math.exp(800.0)
        probs = self.matcher.calibrate_logits([800.0, 799.0, -800.0], temperature=1.0)
        self.assertTrue(all(math.isfinite(p) for p in probs))
        self.assertGreater(probs[0], probs[1])
        self.assertEqual(probs[2], 0.0)

    def test_rrf_fusion_invariant_to_lane_scale_multiplier(self) -> None:
        """Scaling sparse BM25 scores by 100x must NOT alter RRF fused ranking."""
        box_ids = ["BOX-1", "BOX-2", "BOX-3"]
        sparse = [12.0, 8.0, 3.0]
        dense = [0.40, 0.95, 0.85]
        fused_base = self.matcher.fuse_lanes(sparse, dense, box_ids, fusion_mode="rrf")
        fused_scaled = self.matcher.fuse_lanes([s * 100.0 for s in sparse], dense, box_ids, fusion_mode="rrf")

        order_base = sorted(range(3), key=lambda i: -fused_base[i])
        order_scaled = sorted(range(3), key=lambda i: -fused_scaled[i])
        self.assertEqual(order_base, order_scaled)
        self.assertEqual(fused_base, fused_scaled)

    def test_ips_position_bias_boosts_lower_exposure_candidate(self) -> None:
        """Items buried at historical position 10 get higher IPS weight than position 1."""
        q_no_bias = AliquotMatchQuery("Q-NOBIAS", "LN2_VAPOR", 2, tags=("pbmc", "oncology"))
        q_with_ips = AliquotMatchQuery(
            "Q-IPS",
            "LN2_VAPOR",
            2,
            tags=("pbmc", "oncology"),
            historical_positions={"BOX-A": 1, "BOX-C": 8},
        )
        out_plain = self.matcher.match_slots(q_no_bias)
        out_ips = self.matcher.match_slots(q_with_ips)

        weights = {c.box_id: c.ips_weight for c in out_ips.candidates}
        self.assertGreater(weights["BOX-C"], weights["BOX-A"])
        self.assertEqual(out_plain.candidates[0].box_id, "BOX-A")

    def test_zero_relevant_slot_eval_safe_without_zero_division(self) -> None:
        """Evaluating query with 0 relevant slots returns EMPTY_RELEVANT_SET instead of ZeroDivisionError."""
        q = AliquotMatchQuery("Q-EMPTY-GOLD", "LN2_VAPOR", 2, tags=("pbmc",))
        report = self.matcher.evaluate_queries([(q, set())])
        self.assertEqual(report["total_queries"], 1)
        self.assertEqual(report["empty_relevant_count"], 1)
        self.assertEqual(report["mean_ndcg_at_k"], 0.0)
        self.assertEqual(report["per_query"][0]["empty_relevant_status"], "EMPTY_RELEVANT_SET")

    def test_batch_eval_computes_ndcg_recall_and_empty_count(self) -> None:
        """Mixed batch tracks both valid retrieval metrics and empty relevant sets."""
        q_hit = AliquotMatchQuery("Q-HIT", "LN2_VAPOR", 2, tags=("pbmc", "oncology"), top_k=2)
        q_empty = AliquotMatchQuery("Q-NONE", "LN2_VAPOR", 3, tags=("viral-isolate",), top_k=2)
        report = self.matcher.evaluate_queries([(q_hit, {"BOX-A"}), (q_empty, set())])
        self.assertEqual(report["evaluated_non_empty"], 1)
        self.assertEqual(report["empty_relevant_count"], 1)
        self.assertAlmostEqual(report["mean_ndcg_at_k"], 1.0, places=5)
        self.assertAlmostEqual(report["mean_recall_at_k"], 1.0, places=5)

    def test_tombstone_mask_filters_compromised_dewar_from_candidates(self) -> None:
        exc = ThermalExcursionEvent("EXC-2", "DEWAR-LN2-02", None, "LN2_VAPOR", -145.0, -150.0, "2026-12-05T11:50:00Z")
        self.tomb.on_generation_updated(2, "cfg_v1", self.states, excursions=[exc])
        self.dual.on_generation_updated(2, "cfg_v1", self.states)
        self.matcher.on_generation_updated(2, "cfg_v1")

        out = self.matcher.match_slots(AliquotMatchQuery("Q-MASK", "LN2_VAPOR", 2, tags=("pbmc", "oncology")))
        returned_ids = {c.box_id for c in out.candidates}
        self.assertNotIn("BOX-C", returned_ids)
        self.assertEqual(out.masked_filtered_count, 1)

    def test_matcher_cache_invalidates_on_generation_change(self) -> None:
        """Advancing generation_id clears cached MatchOutcome."""
        q = AliquotMatchQuery("Q-CACHE", "LN2_VAPOR", 2, tags=("pbmc",))
        first = self.matcher.match_slots(q)
        second = self.matcher.match_slots(q)
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)

        self.dual.on_generation_updated(3, "cfg_v2", self.states)
        self.tomb.on_generation_updated(3, "cfg_v2", self.states)
        self.matcher.on_generation_updated(3, "cfg_v2")
        third = self.matcher.match_slots(q)
        self.assertFalse(third.cache_hit)
        self.assertEqual(third.generation_id, 3)

    def test_stale_expected_generation_rejected_by_matcher(self) -> None:
        """Caller passing stale expected_generation_id gets explicit STALE_GENERATION_REJECTED."""
        q = AliquotMatchQuery("Q-OLD", "LN2_VAPOR", 2, expected_generation_id=0)
        out = self.matcher.match_slots(q)
        self.assertEqual(out.status_code, "STALE_GENERATION_REJECTED")
        self.assertEqual(out.candidates, ())


if __name__ == "__main__":
    unittest.main()
