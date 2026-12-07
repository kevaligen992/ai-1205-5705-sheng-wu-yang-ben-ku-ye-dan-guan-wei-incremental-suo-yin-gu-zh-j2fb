"""Thermal excursion cascading tombstones and half-open maintenance window compiler."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from typing import Iterable

from biobank_cryo_index.cryo_rack_ingest.contracts import (
    ZONE_SPECS,
    ArbitratedRackState,
    parse_utc_epoch,
)

from .contracts import (
    DewarMaintenanceWindow,
    ThermalExcursionEvent,
    TombstoneMask,
    WindowOverlapConflict,
)


def detect_half_open_overlaps(
    windows: Iterable[DewarMaintenanceWindow],
) -> tuple[dict[str, tuple[DewarMaintenanceWindow, ...]], tuple[WindowOverlapConflict, ...]]:
    """Detect pairwise overlaps in half-open [start, end) windows per target."""
    by_target: dict[str, list[DewarMaintenanceWindow]] = defaultdict(list)
    for win in windows:
        if win.end_epoch <= win.start_epoch:
            continue
        by_target[win.target_id].append(win)

    conflicts: list[WindowOverlapConflict] = []
    ordered_by_target: dict[str, tuple[DewarMaintenanceWindow, ...]] = {}
    for target_id in sorted(by_target):
        win_list = sorted(by_target[target_id], key=lambda w: (-w.version_id, w.window_id))
        ordered_by_target[target_id] = tuple(win_list)
        for i in range(len(win_list)):
            for j in range(i + 1, len(win_list)):
                hi = win_list[i]
                lo = win_list[j]
                ov_start = max(hi.start_epoch, lo.start_epoch)
                ov_end = min(hi.end_epoch, lo.end_epoch)
                # Half-open intervals [a, b) and [b, c) have ov_start == ov_end, so NO overlap!
                if ov_start < ov_end:
                    conflicts.append(
                        WindowOverlapConflict(
                            target_id=target_id,
                            winning_window_id=hi.window_id,
                            winning_version_id=hi.version_id,
                            overridden_window_id=lo.window_id,
                            overridden_version_id=lo.version_id,
                            overlap_start_epoch=ov_start,
                            overlap_end_epoch=ov_end,
                        )
                    )
    return ordered_by_target, tuple(conflicts)


def active_windows_at(
    windows_by_target: dict[str, tuple[DewarMaintenanceWindow, ...]],
    eval_epoch: int,
) -> list[DewarMaintenanceWindow]:
    """Return winning active half-open [start, end) windows at eval_epoch."""
    active: list[DewarMaintenanceWindow] = []
    for target_id in sorted(windows_by_target):
        matching = [
            w
            for w in windows_by_target[target_id]
            if w.start_epoch <= eval_epoch < w.end_epoch
        ]
        if matching:
            # Already sorted by (-version_id, window_id)
            active.append(matching[0])
    return active


def compile_tombstone_mask(
    excursions: Iterable[ThermalExcursionEvent],
    windows: Iterable[DewarMaintenanceWindow],
    rack_states: Iterable[ArbitratedRackState],
    eval_timestamp_utc: str,
    generation_id: int,
    config_hash: str,
    zone_breach_overrides: dict[str, float] | None = None,
) -> TombstoneMask:
    """Compile cascading dewar/rack/box tombstone mask for a specific generation."""
    eval_epoch = parse_utc_epoch(eval_timestamp_utc)
    excursion_list = list(excursions)
    window_list = list(windows)
    state_list = list(rack_states)

    masked_dewars: set[str] = set()
    masked_racks: set[str] = set()
    masked_boxes: set[str] = set()
    reasons: dict[str, str] = {}

    for exc in excursion_list:
        spec = ZONE_SPECS.get(exc.zone)
        threshold = (
            zone_breach_overrides.get(exc.zone, exc.breach_threshold_c)
            if zone_breach_overrides
            else (spec.excursion_breach_c if spec else exc.breach_threshold_c)
        )
        effective_threshold = min(threshold, exc.breach_threshold_c)
        if exc.measured_temp_c >= effective_threshold:
            if exc.rack_id:
                masked_racks.add(exc.rack_id)
                reasons[exc.rack_id] = (
                    f"{exc.excursion_id}: {exc.measured_temp_c:.1f}C >= {effective_threshold:.1f}C ({exc.zone})"
                )
            else:
                masked_dewars.add(exc.dewar_id)
                reasons[exc.dewar_id] = (
                    f"{exc.excursion_id}: {exc.measured_temp_c:.1f}C >= {effective_threshold:.1f}C ({exc.zone})"
                )

    windows_by_target, overlaps = detect_half_open_overlaps(window_list)
    active = active_windows_at(windows_by_target, eval_epoch)
    active_ids: list[str] = []
    for win in active:
        active_ids.append(win.window_id)
        if win.policy_mode == "ALLOW_ONLY":
            continue
        if win.target_id.startswith("DEWAR-"):
            masked_dewars.add(win.target_id)
        elif win.target_id.startswith("RACK-"):
            masked_racks.add(win.target_id)
        else:
            masked_boxes.add(win.target_id)
        reasons.setdefault(win.target_id, f"MAINTENANCE:{win.window_id}:{win.reason}")

    # Cascade from dewar/rack/quarantine state down to box_id
    for st in state_list:
        if st.is_quarantined:
            masked_boxes.add(st.box_id)
            reasons.setdefault(st.box_id, st.status_code)
        elif st.dewar_id in masked_dewars or st.rack_id in masked_racks:
            masked_boxes.add(st.box_id)
            parent_key = st.dewar_id if st.dewar_id in masked_dewars else st.rack_id
            reasons.setdefault(st.box_id, f"CASCADE({parent_key})")

    return TombstoneMask(
        generation_id=generation_id,
        config_hash=config_hash,
        eval_timestamp_utc=eval_timestamp_utc,
        masked_dewars=frozenset(masked_dewars),
        masked_racks=frozenset(masked_racks),
        masked_boxes=frozenset(masked_boxes),
        active_window_ids=tuple(active_ids),
        overlap_conflicts=overlaps,
        excursion_reasons=dict(sorted(reasons.items())),
    )


class GenerationTombstoneCache:
    """Maintains active generation-bound tombstone mask and invalidates on version changes."""

    def __init__(self) -> None:
        self._mask: TombstoneMask | None = None
        self._digest: str = ""
        self._invalidations = 0

    @property
    def current_mask(self) -> TombstoneMask | None:
        return self._mask

    @property
    def invalidations(self) -> int:
        return self._invalidations

    def refresh(
        self,
        excursions: Iterable[ThermalExcursionEvent],
        windows: Iterable[DewarMaintenanceWindow],
        rack_states: Iterable[ArbitratedRackState],
        eval_timestamp_utc: str,
        generation_id: int,
        config_hash: str,
        zone_breach_overrides: dict[str, float] | None = None,
    ) -> TombstoneMask:
        exc_list = list(excursions)
        win_list = list(windows)
        st_list = list(rack_states)
        digest_src = {
            "generation_id": generation_id,
            "config_hash": config_hash,
            "eval_timestamp_utc": eval_timestamp_utc,
            "excursions": [e.excursion_id for e in exc_list],
            "windows": [(w.window_id, w.version_id) for w in win_list],
            "boxes": sorted(s.box_id for s in st_list),
        }
        new_digest = hashlib.sha256(
            json.dumps(digest_src, sort_keys=True).encode("utf-8")
        ).hexdigest()[:16]
        if self._mask is not None and new_digest != self._digest:
            self._invalidations += 1
        elif self._mask is None:
            self._invalidations += 1
        self._digest = new_digest
        self._mask = compile_tombstone_mask(
            excursions=exc_list,
            windows=win_list,
            rack_states=st_list,
            eval_timestamp_utc=eval_timestamp_utc,
            generation_id=generation_id,
            config_hash=config_hash,
            zone_breach_overrides=zone_breach_overrides,
        )
        return self._mask
