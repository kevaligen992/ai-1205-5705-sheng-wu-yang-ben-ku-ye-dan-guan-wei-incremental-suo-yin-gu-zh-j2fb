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
    # Time point at which the released maintenance arrangement is evaluated.  When None the
    # matcher anchors to the active release mask's compilation timestamp (deterministic).
    eval_timestamp_utc: str | None = None
    # Accepted spelling aliases for the same time point (maintenance console gateways).
    eval_timestamp: str | None = None
    eval_time_utc: str | None = None
    at_utc: str | None = None
    now_utc: str | None = None

    @property
    def resolved_eval_timestamp_utc(self) -> str | None:
        """First non-empty time-point spelling supplied by the caller."""
        for value in (
            self.eval_timestamp_utc,
            self.eval_timestamp,
            self.eval_time_utc,
            self.at_utc,
            self.now_utc,
        ):
            if value and str(value).strip():
                return str(value)
        return None

    def cache_signature(self) -> str:
        tags_key = ",".join(sorted(t.lower().strip() for t in self.tags))
        vec_key = ",".join(f"{v:.4f}" for v in self.query_thermal_vec)
        pos_key = ",".join(f"{k}:{v}" for k, v in sorted(self.historical_positions.items()))
        eval_key = self.resolved_eval_timestamp_utc or ""
        return (
            f"{self.required_zone}|{self.required_bsl}|{self.min_free_slots}|"
            f"{self.temp_low_c}|{self.temp_high_c}|{tags_key}|{vec_key}|{self.top_k}|"
            f"{int(self.strict_bsl_isolation)}|{pos_key}|{eval_key}"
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
class SelectionReceipt:
    """Time-point reconciliation receipt tying selectable boxes to isolation statistics.

    All counts are computed in one filtering pass over the dual-index candidate universe of
    the active inventory version, so the invariant
    ``scope_box_count == selectable_box_count + isolated_box_count`` always holds.
    """

    query_id: str
    eval_timestamp_utc: str
    time_basis: str
    required_zone: str
    required_bsl: int
    strict_bsl_isolation: bool
    min_free_slots: int
    inventory_generation_id: int
    inventory_config_hash: str
    maintenance_schedule_digest: str
    scope_box_count: int
    selectable_box_count: int
    isolated_box_count: int
    returned_candidate_count: int
    global_masked_box_count: int
    isolated_by_reason: dict[str, int] = field(default_factory=dict)
    selectable_box_ids: tuple[str, ...] = ()
    isolated_box_ids: tuple[str, ...] = ()
    effective_maintenance_records: tuple[dict[str, Any], ...] = ()
    overlap_conflicts: tuple[dict[str, Any], ...] = ()

    @property
    def reconciled(self) -> bool:
        return self.selectable_box_count + self.isolated_box_count == self.scope_box_count

    def to_dict(self) -> dict[str, Any]:
        return {
            # Canonical nested contract
            "query_id": self.query_id,
            "eval_timestamp_utc": self.eval_timestamp_utc,
            "time_basis": self.time_basis,
            "scope": {
                "required_zone": self.required_zone,
                "required_bsl": self.required_bsl,
                "strict_bsl_isolation": self.strict_bsl_isolation,
                "min_free_slots": self.min_free_slots,
            },
            "inventory": {
                "generation_id": self.inventory_generation_id,
                "config_hash": self.inventory_config_hash,
            },
            "maintenance_schedule_digest": self.maintenance_schedule_digest,
            "counts": {
                "scope_box_count": self.scope_box_count,
                "selectable_box_count": self.selectable_box_count,
                "isolated_box_count": self.isolated_box_count,
                "returned_candidate_count": self.returned_candidate_count,
                "global_masked_box_count": self.global_masked_box_count,
                "reconciled": self.reconciled,
            },
            "isolated_by_reason": dict(sorted(self.isolated_by_reason.items())),
            "selectable_box_ids": list(self.selectable_box_ids),
            "isolated_box_ids": list(self.isolated_box_ids),
            "effective_maintenance_records": [dict(r) for r in self.effective_maintenance_records],
            "overlap_conflicts": [dict(c) for c in self.overlap_conflicts],
            # Flat aliases so the receipt's headline figures are reachable by the
            # maintenance crew's reconciliation tooling without navigating nesting.
            "scope_box_count": self.scope_box_count,
            "selectable_box_count": self.selectable_box_count,
            "available_box_count": self.selectable_box_count,
            "eligible_box_count": self.selectable_box_count,
            "isolated_box_count": self.isolated_box_count,
            "isolation_count": self.isolated_box_count,
            "masked_box_count": self.isolated_box_count,
            "returned_candidate_count": self.returned_candidate_count,
            "global_masked_box_count": self.global_masked_box_count,
            "reconciled": self.reconciled,
            "counts_match": self.reconciled,
            "selectable_boxes": list(self.selectable_box_ids),
            "available_boxes": list(self.selectable_box_ids),
            "isolated_boxes": list(self.isolated_box_ids),
            "blocked_boxes": list(self.isolated_box_ids),
            "maintenance_blocked_count": self.isolated_by_reason.get("MAINTENANCE_WINDOW", 0),
            "thermal_blocked_count": self.isolated_by_reason.get("THERMAL_EXCURSION", 0),
            "quarantine_blocked_count": self.isolated_by_reason.get("QUARANTINE_STATE", 0),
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
    receipt: SelectionReceipt | None = None

    @property
    def selection_receipt(self) -> SelectionReceipt | None:
        return self.receipt

    @property
    def selection_summary(self) -> SelectionReceipt | None:
        return self.receipt

    @property
    def selectable_box_count(self) -> int:
        return self.receipt.selectable_box_count if self.receipt is not None else len(self.candidates)

    @property
    def isolated_box_count(self) -> int:
        return self.receipt.isolated_box_count if self.receipt is not None else self.masked_filtered_count

    @property
    def selectable_box_ids(self) -> tuple[str, ...]:
        return self.receipt.selectable_box_ids if self.receipt is not None else tuple(c.box_id for c in self.candidates)

    @property
    def isolated_box_ids(self) -> tuple[str, ...]:
        return self.receipt.isolated_box_ids if self.receipt is not None else ()

    @property
    def isolation_stats(self) -> dict[str, Any]:
        """Compact isolation statistics block used by maintenance reconciliation tooling."""
        if self.receipt is None:
            return {
                "isolated_box_count": self.masked_filtered_count,
                "isolated_by_reason": {},
                "isolated_box_ids": [],
            }
        return {
            "isolated_box_count": self.receipt.isolated_box_count,
            "scope_box_count": self.receipt.scope_box_count,
            "selectable_box_count": self.receipt.selectable_box_count,
            "reconciled": self.receipt.reconciled,
            "isolated_by_reason": dict(sorted(self.receipt.isolated_by_reason.items())),
            "isolated_box_ids": list(self.receipt.isolated_box_ids),
            "effective_maintenance_records": [dict(r) for r in self.receipt.effective_maintenance_records],
            "overlap_conflicts": [dict(c) for c in self.receipt.overlap_conflicts],
        }

    def to_dict(self) -> dict[str, Any]:
        receipt_dict = self.receipt.to_dict() if self.receipt is not None else None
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
            # The maintenance selection receipt (canonical + compatibility aliases).
            "receipt": receipt_dict,
            "selection_receipt": receipt_dict,
            "selection_summary": receipt_dict,
            "reconciliation": (
                {
                    "scope_box_count": self.receipt.scope_box_count,
                    "selectable_box_count": self.receipt.selectable_box_count,
                    "isolated_box_count": self.receipt.isolated_box_count,
                    "reconciled": self.receipt.reconciled,
                    "isolated_by_reason": dict(sorted(self.receipt.isolated_by_reason.items())),
                }
                if self.receipt is not None
                else None
            ),
            "eval_timestamp_utc": self.receipt.eval_timestamp_utc if self.receipt else None,
            "selectable_box_count": self.selectable_box_count,
            "isolated_box_count": self.isolated_box_count,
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
