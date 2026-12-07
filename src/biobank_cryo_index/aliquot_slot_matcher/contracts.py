"""Data contracts for hybrid aliquot-slot matching, calibration, and retrieval metrics."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class AliquotMatchQuery:
    """Clinical aliquot placement/retrieval request combining metadata and thermal profile."""

    query_id: str
    required_zone: str
    required_bsl: int
    min_free_slots: int = 1
    temp_low_c: float | None = None
    temp_high_c: float | None = None
    tags: tuple[str, ...] = ()
    query_thermal_vec: tuple[float, ...] = (0.9, 0.1, 0.85, 0.9)
    top_k: int = 5
    strict_bsl_isolation: bool = True
    expected_generation_id: int | None = None
    expected_config_hash: str | None = None
    historical_positions: dict[str, int] = field(default_factory=dict)

    def cache_signature(self) -> str:
        tags_key = ",".join(sorted(t.lower().strip() for t in self.tags))
        vec_key = ",".join(f"{v:.4f}" for v in self.query_thermal_vec)
        pos_key = ",".join(f"{k}:{v}" for k, v in sorted(self.historical_positions.items()))
        return (
            f"{self.required_zone}|{self.required_bsl}|{self.min_free_slots}|"
            f"{self.temp_low_c}|{self.temp_high_c}|{tags_key}|{vec_key}|{self.top_k}|"
            f"{int(self.strict_bsl_isolation)}|{pos_key}"
        )


@dataclass(frozen=True)
class MatcherCandidate:
    """Scored candidate cryobox with calibrated probability and fusion breakdown."""

    rank: int
    box_id: str
    dewar_id: str
    rack_id: str
    zone: str
    biosafety_level: int
    free_slots: int
    temp_celsius: float
    bm25_score: float
    dense_similarity: float
    raw_logit: float
    calibrated_prob: float
    fused_score: float
    ips_weight: float
    matched_tags: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "box_id": self.box_id,
            "dewar_id": self.dewar_id,
            "rack_id": self.rack_id,
            "zone": self.zone,
            "biosafety_level": self.biosafety_level,
            "free_slots": self.free_slots,
            "temp_celsius": self.temp_celsius,
            "bm25_score": round(self.bm25_score, 6),
            "dense_similarity": round(self.dense_similarity, 6),
            "raw_logit": round(self.raw_logit, 6),
            "calibrated_prob": round(self.calibrated_prob, 8),
            "fused_score": round(self.fused_score, 6),
            "ips_weight": round(self.ips_weight, 6),
            "matched_tags": list(self.matched_tags),
        }


@dataclass(frozen=True)
class MatchOutcome:
    """Response from aliquot slot matcher including tombstone filtering and cache metadata."""

    query_id: str
    generation_id: int
    config_hash: str
    cache_hit: bool
    status_code: str
    masked_filtered_count: int
    candidates: tuple[MatcherCandidate, ...]
    logsumexp_partition: float = 0.0
    error_detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "generation_id": self.generation_id,
            "config_hash": self.config_hash,
            "cache_hit": self.cache_hit,
            "status_code": self.status_code,
            "masked_filtered_count": self.masked_filtered_count,
            "logsumexp_partition": round(self.logsumexp_partition, 6),
            "candidates": [c.to_dict() for c in self.candidates],
            "error_detail": self.error_detail,
        }


@dataclass(frozen=True)
class RetrievalEvalMetrics:
    """Zero-relevant-safe ranking quality metrics (NDCG@k, Recall@k, MRR)."""

    query_id: str
    k: int
    relevant_count: int
    hit_count: int
    ndcg_at_k: float
    recall_at_k: float
    mrr: float
    empty_relevant_status: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "k": self.k,
            "relevant_count": self.relevant_count,
            "hit_count": self.hit_count,
            "ndcg_at_k": round(self.ndcg_at_k, 6),
            "recall_at_k": round(self.recall_at_k, 6),
            "mrr": round(self.mrr, 6),
            "empty_relevant_status": self.empty_relevant_status,
        }
