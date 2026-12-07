"""Hybrid sparse-dense slot ranking, stabilized LogSumExp, RRF/IPS fusion, and safe metrics."""

from __future__ import annotations

import math
from typing import Sequence

from biobank_cryo_index.biosafety_dual_index.contracts import DualCandidateHit, DualQuerySpec
from biobank_cryo_index.biosafety_dual_index.service import BiosafetyDualIndexService
from biobank_cryo_index.dewar_tombstone_map.contracts import (
    BLOCK_CAUSE_MAINTENANCE,
    BLOCK_CAUSE_OTHER,
    BLOCK_CAUSE_QUARANTINE,
    BLOCK_CAUSE_THERMAL,
)
from biobank_cryo_index.dewar_tombstone_map.dewar_tombstone import DEFAULT_EVAL_TIMESTAMP_UTC
from biobank_cryo_index.dewar_tombstone_map.service import DewarTombstoneService

from .contracts import (
    AliquotMatchQuery,
    MatcherCandidate,
    MatchOutcome,
    RetrievalEvalMetrics,
    SelectionReceipt,
)


def stable_logsumexp(logits: Sequence[float]) -> float:
    """Compute log(sum(exp(x_i))) without overflow/underflow via max-shift."""
    if not logits:
        return float("-inf")
    finite = [float(x) for x in logits if math.isfinite(x)]
    if not finite:
        return float("-inf")
    max_val = max(finite)
    acc = sum(math.exp(x - max_val) for x in finite)
    return max_val + math.log(acc)


def stable_softmax_temperature(logits: Sequence[float], temperature: float = 1.0) -> list[float]:
    """Compute temperature-scaled probabilities using max-shifted LogSumExp."""
    if not logits:
        return []
    temp = max(float(temperature), 1e-6)
    scaled = [float(x) / temp for x in logits]
    lse = stable_logsumexp(scaled)
    if not math.isfinite(lse):
        return [1.0 / len(logits)] * len(logits)
    probs = [math.exp(x - lse) for x in scaled]
    total = sum(probs)
    if total <= 0.0 or not math.isfinite(total):
        return [1.0 / len(logits)] * len(logits)
    return [p / total for p in probs]


def cosine_thermal_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    """Compute cosine similarity minus scaled Euclidean thermal distance over signature vectors."""
    dim = min(len(vec_a), len(vec_b))
    if dim == 0:
        return 0.0
    a = vec_a[:dim]
    b = vec_b[:dim]
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a < 1e-12 or norm_b < 1e-12:
        return 0.0
    cosine = max(-1.0, min(1.0, dot / (norm_a * norm_b)))
    dist = math.sqrt(sum((x - y) ** 2 for x, y in zip(a, b))) / math.sqrt(dim)
    return cosine - 0.25 * dist


def zscore_normalize(values: Sequence[float]) -> list[float]:
    """Standardize heterogeneous lane scores to zero mean and unit variance with zero-var guard."""
    if not values:
        return []
    n = len(values)
    mean = sum(values) / n
    var = sum((v - mean) ** 2 for v in values) / n
    if var <= 1e-12:
        return [0.0] * n
    std = math.sqrt(var)
    return [(v - mean) / std for v in values]


def compute_ips_weight(historical_position: int | None, decay_power: float = 0.65) -> float:
    """Inverse propensity weight correcting首屏 exposure position bias."""
    if historical_position is None or historical_position < 1:
        return 1.0
    propensity = 1.0 / (float(historical_position) ** max(0.0, decay_power))
    return min(4.0, 1.0 / max(propensity, 0.25))


def fuse_sparse_dense_scores(
    sparse_scores: Sequence[float],
    dense_scores: Sequence[float],
    box_ids: Sequence[str],
    ips_weights: Sequence[float],
    fusion_mode: str = "rrf",
    rrf_k: int = 60,
    sparse_weight: float = 0.55,
    dense_weight: float = 0.45,
) -> list[float]:
    """Fuse heterogeneous sparse/dense retrieval lanes cleanly without scale dominance."""
    n = len(box_ids)
    if n == 0:
        return []

    if fusion_mode.lower() == "zscore":
        z_sparse = zscore_normalize(sparse_scores)
        z_dense = zscore_normalize(dense_scores)
        return [
            (sparse_weight * zs + dense_weight * zd) * iw
            for zs, zd, iw in zip(z_sparse, z_dense, ips_weights)
        ]

    # Default RRF: strictly rank-invariant to positive affine/multiplicative scaling of any lane.
    sparse_order = sorted(range(n), key=lambda i: (-sparse_scores[i], box_ids[i]))
    dense_order = sorted(range(n), key=lambda i: (-dense_scores[i], box_ids[i]))
    sparse_ranks = [0] * n
    dense_ranks = [0] * n
    for rank_idx, item_idx in enumerate(sparse_order, start=1):
        sparse_ranks[item_idx] = rank_idx
    for rank_idx, item_idx in enumerate(dense_order, start=1):
        dense_ranks[item_idx] = rank_idx

    fused: list[float] = []
    for i in range(n):
        rrf_val = (sparse_weight / (rrf_k + sparse_ranks[i])) + (
            dense_weight / (rrf_k + dense_ranks[i])
        )
        fused.append(rrf_val * ips_weights[i])
    return fused


def evaluate_query_metrics(
    query_id: str,
    ranked_box_ids: Sequence[str],
    relevant_box_ids: set[str],
    k: int = 5,
) -> RetrievalEvalMetrics:
    """Compute NDCG@k, Recall@k, MRR safely when relevant_box_ids is empty."""
    cutoff = max(1, k)
    top_ids = list(ranked_box_ids[:cutoff])
    rel_count = len(relevant_box_ids)

    if rel_count == 0:
        return RetrievalEvalMetrics(
            query_id=query_id,
            k=cutoff,
            relevant_count=0,
            hit_count=0,
            ndcg_at_k=0.0,
            recall_at_k=0.0,
            mrr=0.0,
            empty_relevant_status="EMPTY_RELEVANT_SET",
        )

    hits = 0
    dcg = 0.0
    mrr = 0.0
    for idx, bid in enumerate(top_ids, start=1):
        if bid in relevant_box_ids:
            hits += 1
            dcg += 1.0 / math.log2(idx + 1.0)
            if mrr == 0.0:
                mrr = 1.0 / float(idx)

    ideal_hits = min(rel_count, cutoff)
    idcg = sum(1.0 / math.log2(i + 1.0) for i in range(1, ideal_hits + 1))
    ndcg = (dcg / idcg) if idcg > 0.0 else 0.0
    recall = float(hits) / float(rel_count)
    return RetrievalEvalMetrics(
        query_id=query_id,
        k=cutoff,
        relevant_count=rel_count,
        hit_count=hits,
        ndcg_at_k=ndcg,
        recall_at_k=recall,
        mrr=mrr,
        empty_relevant_status="OK",
    )


class GenerationBoundSlotMatcher:
    """Combines dual index candidates, tombstone masks, RRF/IPS fusion, and LogSumExp calibration."""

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
        self._dual_index = dual_index
        self._tombstones = tombstone_service
        self._fusion_mode = fusion_mode
        self._rrf_k = rrf_k
        self._sparse_weight = sparse_weight
        self._dense_weight = dense_weight
        self._temperature = softmax_temperature
        self._ips_decay = ips_decay_power
        self._active_generation_id = -1
        self._active_config_hash = ""
        self._active_tomb_fingerprint = ""
        self._cache: dict[tuple[int, str, str, str], MatchOutcome] = {}
        self._invalidations = 0

    def on_generation_updated(self, generation_id: int, config_hash: str) -> int:
        """Invalidate matcher cache whenever upstream generation or config changes."""
        cleared = len(self._cache)
        if generation_id != self._active_generation_id or config_hash != self._active_config_hash:
            self._cache.clear()
            self._invalidations += 1
        self._active_generation_id = generation_id
        self._active_config_hash = config_hash
        return cleared

    @property
    def invalidations(self) -> int:
        return self._invalidations

    def _resolve_eval_time(self, query: AliquotMatchQuery) -> tuple[str, str]:
        """Decide the time point used for maintenance arbitration.

        Precedence: explicit query time (maintenance crew's scan/query moment) -> the active
        release mask's anchor timestamp (propagation/commit time) -> deterministic default.
        The inventory remaining-slot snapshot is always the active generation's book state;
        only the maintenance projection depends on this time point.
        """
        query_ts = query.resolved_eval_timestamp_utc
        if query_ts:
            return query_ts, "QUERY_TIMESTAMP"
        anchor = self._tombstones.anchor_timestamp_utc() if self._tombstones is not None else None
        if anchor:
            return anchor, "RELEASE_ANCHOR"
        return DEFAULT_EVAL_TIMESTAMP_UTC, "DEFAULT_ANCHOR"

    def _sync_schedule_fingerprint(self) -> None:
        """Clear cached selections when the bound maintenance/slot inputs changed in place.

        Maintenance rule updates may be refreshed against the same inventory generation and
        config hash; without this check the matcher would keep serving the old receipt.
        """
        if self._tombstones is None:
            return
        fingerprint = self._tombstones.selection_fingerprint()
        if not fingerprint:
            return
        if fingerprint != self._active_tomb_fingerprint:
            if self._cache:
                self._cache.clear()
            self._invalidations += 1
            self._active_tomb_fingerprint = fingerprint

    def match(self, query: AliquotMatchQuery) -> MatchOutcome:
        stats = self._dual_index.cache_stats()
        active_gen = stats.active_generation_id
        active_cfg = stats.active_config_hash

        if query.expected_generation_id is not None and query.expected_generation_id != active_gen:
            return MatchOutcome(
                query_id=query.query_id,
                generation_id=active_gen,
                config_hash=active_cfg,
                cache_hit=False,
                status_code="STALE_GENERATION_REJECTED",
                masked_filtered_count=0,
                candidates=(),
                error_detail=f"Query generation {query.expected_generation_id} != active {active_gen}",
            )
        if query.expected_config_hash is not None and query.expected_config_hash != active_cfg:
            return MatchOutcome(
                query_id=query.query_id,
                generation_id=active_gen,
                config_hash=active_cfg,
                cache_hit=False,
                status_code="CONFIG_HASH_MISMATCH",
                masked_filtered_count=0,
                candidates=(),
                error_detail=f"Query config {query.expected_config_hash} != active {active_cfg}",
            )

        if active_gen != self._active_generation_id or active_cfg != self._active_config_hash:
            self.on_generation_updated(active_gen, active_cfg)

        eval_ts, time_basis = self._resolve_eval_time(query)
        self._sync_schedule_fingerprint()

        # The resolved evaluation time is part of the key: identical inventory versions at
        # different maintenance time points must not share a cached selection receipt.
        cache_key = (active_gen, active_cfg, query.cache_signature(), eval_ts)
        if cache_key in self._cache:
            cached = self._cache[cache_key]
            return MatchOutcome(
                query_id=cached.query_id,
                generation_id=cached.generation_id,
                config_hash=cached.config_hash,
                cache_hit=True,
                status_code=cached.status_code,
                masked_filtered_count=cached.masked_filtered_count,
                candidates=cached.candidates,
                logsumexp_partition=cached.logsumexp_partition,
                receipt=cached.receipt,
            )

        dual_spec = DualQuerySpec(
            query_id=query.query_id,
            required_zone=query.required_zone,
            required_bsl=query.required_bsl,
            min_free_slots=query.min_free_slots,
            temp_low_c=query.temp_low_c,
            temp_high_c=query.temp_high_c,
            tags=query.tags,
            strict_bsl_isolation=query.strict_bsl_isolation,
            generation_id=active_gen,
            config_hash=active_cfg,
        )
        dual_out = self._dual_index.query_candidates(dual_spec)
        if dual_out.status_code != "OK":
            return MatchOutcome(
                query_id=query.query_id,
                generation_id=dual_out.generation_id,
                config_hash=dual_out.config_hash,
                cache_hit=False,
                status_code=dual_out.status_code,
                masked_filtered_count=0,
                candidates=(),
                error_detail=dual_out.rejected_reason,
            )

        # Project the SAME released maintenance schedule at the query time point using the
        # shared compiler/arbitration used by the release path.
        mask = (
            self._tombstones.resolve_mask_at(eval_ts)
            if self._tombstones is not None
            else None
        )

        visible_hits: list[DualCandidateHit] = []
        blocked_ids: list[str] = []
        reason_counts: dict[str, int] = {
            BLOCK_CAUSE_MAINTENANCE: 0,
            BLOCK_CAUSE_THERMAL: 0,
            BLOCK_CAUSE_QUARANTINE: 0,
            BLOCK_CAUSE_OTHER: 0,
        }
        masked_count = 0
        for hit in dual_out.hits:
            st = hit.state
            if mask is not None and mask.is_box_masked(st.box_id, st.dewar_id, st.rack_id):
                masked_count += 1
                cause = mask.block_cause_for_box(st.box_id, st.dewar_id, st.rack_id)
                if cause not in reason_counts:
                    cause = BLOCK_CAUSE_OTHER
                reason_counts[cause] += 1
                blocked_ids.append(st.box_id)
                continue
            visible_hits.append(hit)

        scope_count = len(dual_out.hits)

        if not visible_hits:
            receipt = self._build_receipt(
                query=query,
                eval_ts=eval_ts,
                time_basis=time_basis,
                active_gen=active_gen,
                active_cfg=active_cfg,
                mask=mask,
                scope_count=scope_count,
                visible_count=0,
                masked_count=masked_count,
                reason_counts=reason_counts,
                ordered_visible_ids=(),
                blocked_ids=blocked_ids,
                returned_count=0,
            )
            empty_outcome = MatchOutcome(
                query_id=query.query_id,
                generation_id=active_gen,
                config_hash=active_cfg,
                cache_hit=False,
                status_code="NO_ELIGIBLE_SLOTS",
                masked_filtered_count=masked_count,
                candidates=(),
                logsumexp_partition=0.0,
                receipt=receipt,
            )
            self._cache[cache_key] = empty_outcome
            return empty_outcome

        sparse_scores = [h.bm25_score for h in visible_hits]
        dense_scores = [
            cosine_thermal_similarity(query.query_thermal_vec, h.state.thermal_signature)
            for h in visible_hits
        ]
        box_ids = [h.state.box_id for h in visible_hits]
        ips_weights = [
            compute_ips_weight(query.historical_positions.get(bid), self._ips_decay)
            for bid in box_ids
        ]
        fused_scores = fuse_sparse_dense_scores(
            sparse_scores=sparse_scores,
            dense_scores=dense_scores,
            box_ids=box_ids,
            ips_weights=ips_weights,
            fusion_mode=self._fusion_mode,
            rrf_k=self._rrf_k,
            sparse_weight=self._sparse_weight,
            dense_weight=self._dense_weight,
        )

        # Logits combine fused score and capacity margin before stabilized LogSumExp calibration.
        raw_logits = [
            (fused * 25.0) + 0.05 * math.log1p(max(0, h.state.free_slots))
            for fused, h in zip(fused_scores, visible_hits)
        ]
        lse_val = stable_logsumexp([x / max(self._temperature, 1e-6) for x in raw_logits])
        probs = stable_softmax_temperature(raw_logits, temperature=self._temperature)

        scored_indices = sorted(
            range(len(visible_hits)),
            key=lambda i: (-fused_scores[i], -probs[i], -visible_hits[i].state.free_slots, box_ids[i]),
        )
        # Full ranked selectable list (before top_k truncation) drives the receipt totals so
        # that len(candidates) never has to equal selectable_box_count.
        ordered_visible_ids = tuple(box_ids[i] for i in scored_indices)
        top_indices = scored_indices[: max(1, query.top_k)]

        candidates: list[MatcherCandidate] = []
        for rank_idx, idx in enumerate(top_indices, start=1):
            hit = visible_hits[idx]
            st = hit.state
            candidates.append(
                MatcherCandidate(
                    rank=rank_idx,
                    box_id=st.box_id,
                    dewar_id=st.dewar_id,
                    rack_id=st.rack_id,
                    zone=st.zone,
                    biosafety_level=st.biosafety_level,
                    free_slots=st.free_slots,
                    temp_celsius=st.temp_celsius,
                    bm25_score=sparse_scores[idx],
                    dense_similarity=dense_scores[idx],
                    raw_logit=raw_logits[idx],
                    calibrated_prob=probs[idx],
                    fused_score=fused_scores[idx],
                    ips_weight=ips_weights[idx],
                    matched_tags=hit.matched_tags,
                )
            )

        receipt = self._build_receipt(
            query=query,
            eval_ts=eval_ts,
            time_basis=time_basis,
            active_gen=active_gen,
            active_cfg=active_cfg,
            mask=mask,
            scope_count=scope_count,
            visible_count=len(visible_hits),
            masked_count=masked_count,
            reason_counts=reason_counts,
            ordered_visible_ids=ordered_visible_ids,
            blocked_ids=blocked_ids,
            returned_count=len(candidates),
        )

        outcome = MatchOutcome(
            query_id=query.query_id,
            generation_id=active_gen,
            config_hash=active_cfg,
            cache_hit=False,
            status_code="OK",
            masked_filtered_count=masked_count,
            candidates=tuple(candidates),
            logsumexp_partition=lse_val,
            receipt=receipt,
        )
        self._cache[cache_key] = outcome
        return outcome

    @staticmethod
    def _build_receipt(
        query: AliquotMatchQuery,
        eval_ts: str,
        time_basis: str,
        active_gen: int,
        active_cfg: str,
        mask: object,
        scope_count: int,
        visible_count: int,
        masked_count: int,
        reason_counts: dict[str, int],
        ordered_visible_ids: tuple[str, ...],
        blocked_ids: list[str],
        returned_count: int,
    ) -> SelectionReceipt:
        effective_records: tuple[dict[str, object], ...] = ()
        overlap_conflicts: tuple[dict[str, object], ...] = ()
        schedule_digest = ""
        global_masked = 0
        if mask is not None:
            effective_records = tuple(r.to_dict() for r in mask.effective_records)  # type: ignore[attr-defined]
            overlap_conflicts = tuple(
                {
                    "target_id": c.target_id,
                    "winning_window_id": c.winning_window_id,
                    "winning_version_id": c.winning_version_id,
                    "overridden_window_id": c.overridden_window_id,
                    "overridden_version_id": c.overridden_version_id,
                    "overlap_start_epoch": c.overlap_start_epoch,
                    "overlap_end_epoch": c.overlap_end_epoch,
                    "status_code": c.status_code,
                }
                for c in mask.overlap_conflicts  # type: ignore[attr-defined]
            )
            schedule_digest = getattr(mask, "schedule_digest", "")
            global_masked = len(mask.masked_boxes)  # type: ignore[attr-defined]

        return SelectionReceipt(
            query_id=query.query_id,
            eval_timestamp_utc=eval_ts,
            time_basis=time_basis,
            required_zone=query.required_zone,
            required_bsl=query.required_bsl,
            strict_bsl_isolation=query.strict_bsl_isolation,
            min_free_slots=query.min_free_slots,
            inventory_generation_id=active_gen,
            inventory_config_hash=active_cfg,
            maintenance_schedule_digest=schedule_digest,
            scope_box_count=scope_count,
            selectable_box_count=visible_count,
            isolated_box_count=masked_count,
            returned_candidate_count=returned_count,
            global_masked_box_count=global_masked,
            isolated_by_reason={k: v for k, v in reason_counts.items() if v},
            selectable_box_ids=ordered_visible_ids,
            isolated_box_ids=tuple(sorted(blocked_ids)),
            effective_maintenance_records=effective_records,
            overlap_conflicts=overlap_conflicts,
        )
