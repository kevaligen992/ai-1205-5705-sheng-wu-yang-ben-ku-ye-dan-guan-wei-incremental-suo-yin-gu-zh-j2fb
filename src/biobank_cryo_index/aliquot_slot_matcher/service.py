"""Public facade service for hybrid aliquot-slot retrieval, calibration, and evaluation."""

from __future__ import annotations

from typing import Iterable, Sequence

from biobank_cryo_index.biosafety_dual_index.service import BiosafetyDualIndexService
from biobank_cryo_index.dewar_tombstone_map.service import DewarTombstoneService

from .contracts import AliquotMatchQuery, MatchOutcome, RetrievalEvalMetrics
from .slot_retriever import (
    GenerationBoundSlotMatcher,
    evaluate_query_metrics,
    fuse_sparse_dense_scores,
    stable_logsumexp,
    stable_softmax_temperature,
)


class AliquotSlotMatcherService:
    """Provides generation-aware hybrid slot retrieval and safe ranking evaluation."""

    def __init__(
        self,
        dual_index: BiosafetyDualIndexService,
        tombstone_service: DewarTombstoneService,
        fusion_mode: str = "rrf",
        rrf_k: int = 60,
        sparse_weight: float = 0.55,
        dense_weight: float = 0.45,
        softmax_temperature: float = 0.85,
        ips_decay_power: float = 0.65,
    ) -> None:
        self._matcher = GenerationBoundSlotMatcher(
            dual_index=dual_index,
            tombstone_service=tombstone_service,
            fusion_mode=fusion_mode,
            rrf_k=rrf_k,
            sparse_weight=sparse_weight,
            dense_weight=dense_weight,
            softmax_temperature=softmax_temperature,
            ips_decay_power=ips_decay_power,
        )

    def on_generation_updated(self, generation_id: int, config_hash: str) -> int:
        return self._matcher.on_generation_updated(generation_id, config_hash)

    def invalidation_count(self) -> int:
        return self._matcher.invalidations

    def match_slots(self, query: AliquotMatchQuery) -> MatchOutcome:
        return self._matcher.match(query)

    def evaluate_queries(
        self,
        queries_with_gold: Iterable[tuple[AliquotMatchQuery, set[str]]],
    ) -> dict[str, object]:
        per_query: list[RetrievalEvalMetrics] = []
        empty_count = 0
        for query, relevant in queries_with_gold:
            outcome = self._matcher.match(query)
            ranked = [c.box_id for c in outcome.candidates]
            metric = evaluate_query_metrics(query.query_id, ranked, relevant, k=query.top_k)
            if metric.empty_relevant_status == "EMPTY_RELEVANT_SET":
                empty_count += 1
            per_query.append(metric)

        non_empty = [m for m in per_query if m.relevant_count > 0]
        mean_ndcg = sum(m.ndcg_at_k for m in non_empty) / len(non_empty) if non_empty else 0.0
        mean_recall = sum(m.recall_at_k for m in non_empty) / len(non_empty) if non_empty else 0.0
        mean_mrr = sum(m.mrr for m in non_empty) / len(non_empty) if non_empty else 0.0

        return {
            "total_queries": len(per_query),
            "evaluated_non_empty": len(non_empty),
            "empty_relevant_count": empty_count,
            "mean_ndcg_at_k": round(mean_ndcg, 6),
            "mean_recall_at_k": round(mean_recall, 6),
            "mean_mrr": round(mean_mrr, 6),
            "per_query": [m.to_dict() for m in per_query],
        }

    @staticmethod
    def calibrate_logits(logits: Sequence[float], temperature: float = 1.0) -> list[float]:
        return stable_softmax_temperature(logits, temperature=temperature)

    @staticmethod
    def logsumexp(logits: Sequence[float]) -> float:
        return stable_logsumexp(logits)

    @staticmethod
    def fuse_lanes(
        sparse_scores: Sequence[float],
        dense_scores: Sequence[float],
        box_ids: Sequence[str],
        ips_weights: Sequence[float] | None = None,
        fusion_mode: str = "rrf",
        rrf_k: int = 60,
    ) -> list[float]:
        weights = ips_weights if ips_weights is not None else [1.0] * len(box_ids)
        return fuse_sparse_dense_scores(
            sparse_scores=sparse_scores,
            dense_scores=dense_scores,
            box_ids=box_ids,
            ips_weights=weights,
            fusion_mode=fusion_mode,
            rrf_k=rrf_k,
        )
