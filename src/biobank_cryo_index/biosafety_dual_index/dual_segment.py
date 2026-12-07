"""Dual inverted + bisect numeric range segment builder and generation-bound cache."""

from __future__ import annotations

import bisect
import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from typing import Iterable

from biobank_cryo_index.cryo_rack_ingest.contracts import ArbitratedRackState

from .contracts import (
    DualCandidateHit,
    DualIndexSegment,
    DualQueryOutcome,
    DualQuerySpec,
    IndexCacheStats,
)

TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9_+-]+")


def tokenize_box_metadata(state: ArbitratedRackState) -> tuple[str, ...]:
    """Extract normalized sparse terms from box tags, zone, format, and rack identifiers."""
    tokens: list[str] = [
        state.zone.lower(),
        f"bsl{state.biosafety_level}",
        state.box_format.lower(),
        state.dewar_id.lower(),
        state.rack_id.lower(),
    ]
    for tag in state.specimen_tags:
        for part in TOKEN_SPLIT_RE.split(tag.lower().strip()):
            if part:
                tokens.append(part)
    return tuple(tokens)


def compute_states_digest(states: Iterable[ArbitratedRackState]) -> str:
    """Compute canonical digest of rack states to detect upstream mutations."""
    ordered = sorted((s.to_dict() for s in states), key=lambda d: str(d["box_id"]))
    raw = json.dumps(ordered, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def build_dual_segment(
    states: Iterable[ArbitratedRackState],
    generation_id: int,
    config_hash: str,
    bm25_k1: float = 1.4,
    bm25_b: float = 0.72,
) -> DualIndexSegment:
    """Build inverted postings lists and sorted bisect arrays for numeric temp/free queries."""
    state_list = sorted((s for s in states if not s.is_quarantined), key=lambda s: s.box_id)
    states_by_box: dict[str, ArbitratedRackState] = {}
    zone_postings: dict[str, set[str]] = defaultdict(set)
    bsl_postings: dict[int, set[str]] = defaultdict(set)
    tag_postings: dict[str, set[str]] = defaultdict(set)
    dewar_postings: dict[str, set[str]] = defaultdict(set)
    sorted_temps: list[tuple[float, str]] = []
    sorted_free: list[tuple[int, str]] = []
    doc_tokens: dict[str, tuple[str, ...]] = {}
    doc_freq: dict[str, int] = defaultdict(int)

    total_len = 0
    for st in state_list:
        states_by_box[st.box_id] = st
        zone_postings[st.zone].add(st.box_id)
        bsl_postings[st.biosafety_level].add(st.box_id)
        dewar_postings[st.dewar_id].add(st.box_id)
        sorted_temps.append((st.temp_celsius, st.box_id))
        sorted_free.append((st.free_slots, st.box_id))

        toks = tokenize_box_metadata(st)
        doc_tokens[st.box_id] = toks
        total_len += len(toks)
        for unique_tok in set(toks):
            tag_postings[unique_tok].add(st.box_id)
            doc_freq[unique_tok] += 1

    sorted_temps.sort()
    sorted_free.sort()
    avg_doc_len = (total_len / len(state_list)) if state_list else 1.0

    return DualIndexSegment(
        generation_id=generation_id,
        config_hash=config_hash,
        upstream_digest=compute_states_digest(state_list),
        bm25_k1=bm25_k1,
        bm25_b=bm25_b,
        states_by_box=states_by_box,
        zone_postings=dict(zone_postings),
        bsl_postings=dict(bsl_postings),
        tag_postings=dict(tag_postings),
        dewar_postings=dict(dewar_postings),
        sorted_temps=sorted_temps,
        sorted_free=sorted_free,
        doc_tokens=doc_tokens,
        doc_freq=dict(doc_freq),
        avg_doc_len=avg_doc_len,
    )


def _range_box_ids_temp(segment: DualIndexSegment, low_c: float | None, high_c: float | None) -> set[str]:
    if not segment.sorted_temps:
        return set()
    lo_idx = 0 if low_c is None else bisect.bisect_left(segment.sorted_temps, (low_c, ""))
    hi_idx = len(segment.sorted_temps) if high_c is None else bisect.bisect_left(segment.sorted_temps, (high_c, ""))
    return {box_id for _, box_id in segment.sorted_temps[lo_idx:hi_idx]}


def _range_box_ids_free(segment: DualIndexSegment, min_free: int) -> set[str]:
    if not segment.sorted_free:
        return set()
    lo_idx = bisect.bisect_left(segment.sorted_free, (min_free, ""))
    return {box_id for _, box_id in segment.sorted_free[lo_idx:]}


def _score_bm25(segment: DualIndexSegment, box_id: str, query_terms: list[str]) -> tuple[float, tuple[str, ...]]:
    n_docs = len(segment.states_by_box)
    if n_docs == 0:
        return 0.0, ()
    toks = segment.doc_tokens.get(box_id, ())
    if not toks:
        return 0.0, ()
    tf_map = Counter(toks)
    dl = len(toks)
    norm_factor = segment.bm25_k1 * (1.0 - segment.bm25_b + segment.bm25_b * (dl / max(segment.avg_doc_len, 1e-9)))
    score = 0.0
    matched: list[str] = []
    for term in query_terms:
        tf = tf_map.get(term, 0)
        if tf <= 0:
            continue
        matched.append(term)
        df = segment.doc_freq.get(term, 0)
        idf = math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))
        score += idf * ((tf * (segment.bm25_k1 + 1.0)) / (tf + norm_factor))
    return score, tuple(matched)


class GenerationBoundDualIndex:
    """Maintains active dual segment and generation/config-hash invalidated query cache."""

    def __init__(self) -> None:
        self._segment: DualIndexSegment | None = None
        self._cache: dict[tuple[int, str, str, str], tuple[DualCandidateHit, ...]] = {}
        self._cache_hits = 0
        self._cache_misses = 0
        self._invalidations = 0
        self._stale_rejects = 0

    @property
    def segment(self) -> DualIndexSegment | None:
        return self._segment

    def activate_segment(self, segment: DualIndexSegment) -> int:
        """Install new generation segment and invalidate stale cached query results."""
        cleared = len(self._cache)
        if self._segment is None or (
            self._segment.generation_id != segment.generation_id
            or self._segment.config_hash != segment.config_hash
            or self._segment.upstream_digest != segment.upstream_digest
        ):
            self._cache.clear()
            self._invalidations += 1
        self._segment = segment
        return cleared

    def query(self, spec: DualQuerySpec) -> DualQueryOutcome:
        if self._segment is None:
            return DualQueryOutcome(
                generation_id=-1,
                config_hash="",
                cache_hit=False,
                status_code="INDEX_NOT_INITIALIZED",
                hits=(),
                rejected_reason="No active dual index segment installed",
            )

        seg = self._segment
        if spec.generation_id is not None and spec.generation_id != seg.generation_id:
            self._stale_rejects += 1
            return DualQueryOutcome(
                generation_id=seg.generation_id,
                config_hash=seg.config_hash,
                cache_hit=False,
                status_code="STALE_GENERATION_CACHE",
                hits=(),
                rejected_reason=f"Requested generation {spec.generation_id} != active {seg.generation_id}",
            )
        if spec.config_hash is not None and spec.config_hash != seg.config_hash:
            self._stale_rejects += 1
            return DualQueryOutcome(
                generation_id=seg.generation_id,
                config_hash=seg.config_hash,
                cache_hit=False,
                status_code="CONFIG_HASH_MISMATCH",
                hits=(),
                rejected_reason=f"Requested config_hash {spec.config_hash} != active {seg.config_hash}",
            )

        cache_key = (seg.generation_id, seg.config_hash, seg.upstream_digest, spec.signature())
        if cache_key in self._cache:
            self._cache_hits += 1
            return DualQueryOutcome(
                generation_id=seg.generation_id,
                config_hash=seg.config_hash,
                cache_hit=True,
                status_code="OK",
                hits=self._cache[cache_key],
            )

        self._cache_misses += 1
        zone_set = seg.zone_postings.get(spec.required_zone, set())
        if not zone_set:
            self._cache[cache_key] = ()
            return DualQueryOutcome(seg.generation_id, seg.config_hash, False, "OK", ())

        # Strict BSL isolation prevents cross-contamination across biosafety tiers.
        if spec.strict_bsl_isolation or spec.required_bsl in {1, 2, 3}:
            bsl_set = seg.bsl_postings.get(spec.required_bsl, set())
        else:
            bsl_set = set()

        free_set = _range_box_ids_free(seg, spec.min_free_slots)
        temp_set = _range_box_ids_temp(seg, spec.temp_low_c, spec.temp_high_c)
        candidate_ids = zone_set & bsl_set & free_set & temp_set

        query_terms: list[str] = [spec.required_zone.lower(), f"bsl{spec.required_bsl}"]
        for raw_tag in spec.tags:
            for part in TOKEN_SPLIT_RE.split(raw_tag.lower().strip()):
                if part:
                    query_terms.append(part)

        hits: list[DualCandidateHit] = []
        for box_id in sorted(candidate_ids):
            bm25, matched = _score_bm25(seg, box_id, query_terms)
            hits.append(
                DualCandidateHit(
                    state=seg.states_by_box[box_id],
                    bm25_score=bm25,
                    matched_tags=matched,
                    doc_len=len(seg.doc_tokens.get(box_id, ())),
                )
            )
        hits.sort(key=lambda h: (-h.bm25_score, -h.state.free_slots, h.state.box_id))
        result_tuple = tuple(hits)
        self._cache[cache_key] = result_tuple
        return DualQueryOutcome(seg.generation_id, seg.config_hash, False, "OK", result_tuple)

    def stats(self) -> IndexCacheStats:
        seg = self._segment
        return IndexCacheStats(
            active_generation_id=seg.generation_id if seg else -1,
            active_config_hash=seg.config_hash if seg else "",
            cached_queries=len(self._cache),
            cache_hits=self._cache_hits,
            cache_misses=self._cache_misses,
            invalidations=self._invalidations,
            stale_rejects=self._stale_rejects,
            segment_box_count=len(seg.states_by_box) if seg else 0,
        )
