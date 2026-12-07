"""Unit tests for biosafety_dual_index: BSL isolation, bisect range index, and cache invalidation."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from biobank_cryo_index.biosafety_dual_index import (
    BiosafetyDualIndexService,
    DualQuerySpec,
)
from biobank_cryo_index.cryo_rack_ingest import ArbitratedRackState


def _box(
    box_id: str,
    zone: str = "LN2_VAPOR",
    bsl: int = 2,
    free_slots: int = 35,
    temp_c: float = -190.5,
    tags: tuple[str, ...] = ("pbmc", "oncology"),
    quarantined: bool = False,
) -> ArbitratedRackState:
    cap = 81
    return ArbitratedRackState(
        box_id=box_id,
        dewar_id="DEWAR-LN2-01",
        rack_id="RACK-A1",
        zone=zone,
        biosafety_level=bsl,
        box_format="9x9",
        capacity=cap,
        free_slots=0 if quarantined else free_slots,
        occupied_slots=cap - free_slots,
        reserved_slots=0,
        quarantined_slots=free_slots if quarantined else 0,
        temp_celsius=temp_c,
        is_quarantined=quarantined,
        status_code="EXPLICIT_QUARANTINE" if quarantined else "READY",
        specimen_tags=tags,
        thermal_signature=(0.95, 0.08, 0.90, 0.92),
        winning_event_id=f"EV-{box_id}",
        winning_rule_id="R_SYNC",
        updated_at_utc="2026-12-05T10:00:00Z",
    )


class TestBiosafetyDualIndex(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = BiosafetyDualIndexService()
        self.states = [
            _box("BOX-BSL1", zone="MECH_80", bsl=1, free_slots=50, temp_c=-81.0, tags=("serum", "plasma")),
            _box("BOX-BSL2-A", zone="LN2_VAPOR", bsl=2, free_slots=30, temp_c=-191.0, tags=("pbmc", "oncology")),
            _box("BOX-BSL2-B", zone="LN2_VAPOR", bsl=2, free_slots=12, temp_c=-186.0, tags=("pbmc", "biopsy", "cohort", "frozen", "aliquot")),
            _box("BOX-BSL3", zone="LN2_VAPOR", bsl=3, free_slots=45, temp_c=-192.5, tags=("viral-isolate", "pbmc")),
            _box("BOX-QUAR", zone="LN2_VAPOR", bsl=2, free_slots=40, temp_c=-190.0, quarantined=True),
        ]
        self.svc.on_generation_updated(1, "cfg_v1", self.states)

    def test_strict_bsl_isolation_prevents_cross_tier_placement(self) -> None:
        q_bsl2 = DualQuerySpec(query_id="Q2", required_zone="LN2_VAPOR", required_bsl=2, tags=("pbmc",))
        out2 = self.svc.query_candidates(q_bsl2)
        ids2 = {h.state.box_id for h in out2.hits}
        self.assertEqual(ids2, {"BOX-BSL2-A", "BOX-BSL2-B"})
        self.assertNotIn("BOX-BSL3", ids2)

        q_bsl3 = DualQuerySpec(query_id="Q3", required_zone="LN2_VAPOR", required_bsl=3, tags=("pbmc",))
        out3 = self.svc.query_candidates(q_bsl3)
        self.assertEqual([h.state.box_id for h in out3.hits], ["BOX-BSL3"])

    def test_bisect_numeric_temp_and_free_slot_ranges(self) -> None:
        q = DualQuerySpec(
            query_id="Q-RANGE",
            required_zone="LN2_VAPOR",
            required_bsl=2,
            min_free_slots=20,
            temp_low_c=-195.0,
            temp_high_c=-188.0,
        )
        out = self.svc.query_candidates(q)
        self.assertEqual([h.state.box_id for h in out.hits], ["BOX-BSL2-A"])

    def test_quarantined_boxes_excluded_from_dual_segment(self) -> None:
        q = DualQuerySpec(query_id="Q-ALL", required_zone="LN2_VAPOR", required_bsl=2)
        out = self.svc.query_candidates(q)
        ids = {h.state.box_id for h in out.hits}
        self.assertNotIn("BOX-QUAR", ids)

    def test_bm25_ranks_higher_tag_overlap_first(self) -> None:
        q = DualQuerySpec(
            query_id="Q-TAG",
            required_zone="LN2_VAPOR",
            required_bsl=2,
            tags=("oncology", "pbmc"),
        )
        out = self.svc.query_candidates(q)
        self.assertEqual(out.hits[0].state.box_id, "BOX-BSL2-A")
        self.assertGreater(out.hits[0].bm25_score, out.hits[1].bm25_score)

    def test_generation_and_config_hash_cache_invalidation(self) -> None:
        """Changing generation_id or BM25 config_hash invalidates cached queries."""
        q = DualQuerySpec(query_id="Q-CACHE", required_zone="LN2_VAPOR", required_bsl=2, tags=("oncology",))
        first = self.svc.query_candidates(q)
        second = self.svc.query_candidates(q)
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)

        cleared = self.svc.on_generation_updated(2, "cfg_v2", self.states, bm25_k1=2.2, bm25_b=0.5)
        self.assertEqual(cleared, 1)
        third = self.svc.query_candidates(q)
        self.assertFalse(third.cache_hit)
        self.assertEqual(third.generation_id, 2)
        self.assertNotAlmostEqual(third.hits[0].bm25_score, first.hits[0].bm25_score, places=4)

    def test_stale_generation_query_explicitly_rejected(self) -> None:
        """Explicitly querying an outdated generation or config hash returns STALE status."""
        stale_q = DualQuerySpec(
            query_id="Q-STALE",
            required_zone="LN2_VAPOR",
            required_bsl=2,
            generation_id=0,
        )
        out = self.svc.query_candidates(stale_q)
        self.assertEqual(out.status_code, "STALE_GENERATION_CACHE")
        self.assertEqual(out.hits, ())

        bad_cfg = DualQuerySpec(
            query_id="Q-CFG",
            required_zone="LN2_VAPOR",
            required_bsl=2,
            config_hash="wrong_hash",
        )
        out_cfg = self.svc.query_candidates(bad_cfg)
        self.assertEqual(out_cfg.status_code, "CONFIG_HASH_MISMATCH")


if __name__ == "__main__":
    unittest.main()
