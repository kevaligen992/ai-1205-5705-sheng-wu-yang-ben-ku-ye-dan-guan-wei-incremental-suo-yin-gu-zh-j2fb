"""Thermal excursion cascading tombstones and half-open maintenance window compiler.

The maintenance arbitration in this module is the single source of truth shared by:

* release propagation (``CryoGenerationCommitter`` compiles the mask at commit time), and
* selection queries (``GenerationBoundSlotMatcher`` recompiles the *same* released schedule
  at the query's evaluation time point).

Time point selection contract
-----------------------------
The remaining-slot snapshot (余位) always comes from the active inventory generation's
committed ``ArbitratedRackState`` rows (the book snapshot bound by
``(generation_id, config_hash, state_digest)``).  The maintenance arrangement (维护安排)
is the versioned window bundle carried by that same release.  A selection query chooses the
time point with this precedence:

1. ``AliquotMatchQuery.eval_timestamp_utc`` (the maintenance crew's scan/query moment);
2. the evaluation anchor of the active release mask (the commit/propagation timestamp);
3. the deterministic module default ``DEFAULT_EVAL_TIMESTAMP_UTC``.

At every time point the half-open rule ``[start, end)`` and the deterministic
``(-version_id, window_id)`` winner order are applied, so release and selection can never
disagree on which maintenance record is valid.
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Iterable

from biobank_cryo_index.cryo_rack_ingest.contracts import (
    ZONE_SPECS,
    ArbitratedRackState,
    parse_utc_epoch,
)

from .contracts import (
    BLOCK_CAUSE_MAINTENANCE,
    BLOCK_CAUSE_OTHER,
    BLOCK_CAUSE_QUARANTINE,
    BLOCK_CAUSE_THERMAL,
    ActiveMaintenanceRecord,
    DewarMaintenanceWindow,
    ThermalExcursionEvent,
    TombstoneMask,
    WindowOverlapConflict,
)

DEFAULT_EVAL_TIMESTAMP_UTC = "2026-12-05T12:00:00Z"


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


def _canonical_window_payload(w: DewarMaintenanceWindow) -> list[Any]:
    return [
        w.window_id,
        w.target_id,
        w.start_utc,
        w.end_utc,
        w.version_id,
        w.policy_mode,
        w.reason,
    ]


def compute_schedule_digest(windows: Iterable[DewarMaintenanceWindow]) -> str:
    """Stable digest of the full versioned maintenance arrangement (times/policy included)."""
    payload = sorted((_canonical_window_payload(w) for w in windows), key=lambda p: str(p[0]))
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    return hashlib.sha256(raw).hexdigest()[:16]


@dataclass(frozen=True)
class MaintenanceResolution:
    """Deterministic arbitration result for one maintenance schedule at one time point."""

    eval_timestamp_utc: str
    eval_epoch: int
    active_windows: tuple[DewarMaintenanceWindow, ...]
    active_window_ids: tuple[str, ...]
    conflicts: tuple[WindowOverlapConflict, ...]
    schedule_digest: str

    def winning_window_for(self, target_id: str) -> DewarMaintenanceWindow | None:
        for win in self.active_windows:
            if win.target_id == target_id:
                return win
        return None

    def effective_records(self) -> tuple[ActiveMaintenanceRecord, ...]:
        records: list[ActiveMaintenanceRecord] = []
        for win in self.active_windows:
            records.append(
                ActiveMaintenanceRecord(
                    target_id=win.target_id,
                    window_id=win.window_id,
                    version_id=win.version_id,
                    policy_mode=win.policy_mode,
                    start_utc=win.start_utc,
                    end_utc=win.end_utc,
                    blocks_target=win.policy_mode != "ALLOW_ONLY",
                )
            )
        return tuple(records)


class MaintenanceSchedule:
    """Immutable released maintenance arrangement with version-overlap arbitration.

    A schedule is bound to one released inventory generation.  ``resolve`` is pure and may
    be called repeatedly at different query time points; every call applies the same
    half-open and highest-version arbitration used by the release path.
    """

    def __init__(self, windows: Iterable[DewarMaintenanceWindow]) -> None:
        self._windows = tuple(windows)
        valid_windows = [w for w in self._windows if w.end_epoch > w.start_epoch]
        self._by_target, self._conflicts = detect_half_open_overlaps(valid_windows)
        self._digest = compute_schedule_digest(self._windows)

    @property
    def windows(self) -> tuple[DewarMaintenanceWindow, ...]:
        return self._windows

    @property
    def windows_by_target(self) -> dict[str, tuple[DewarMaintenanceWindow, ...]]:
        return self._by_target

    @property
    def conflicts(self) -> tuple[WindowOverlapConflict, ...]:
        return self._conflicts

    @property
    def digest(self) -> str:
        return self._digest

    def resolve(self, eval_timestamp_utc: str) -> MaintenanceResolution:
        eval_epoch = parse_utc_epoch(eval_timestamp_utc)
        active = tuple(active_windows_at(self._by_target, eval_epoch))
        return MaintenanceResolution(
            eval_timestamp_utc=eval_timestamp_utc,
            eval_epoch=eval_epoch,
            active_windows=active,
            active_window_ids=tuple(w.window_id for w in active),
            conflicts=self._conflicts,
            schedule_digest=self._digest,
        )


def resolve_maintenance_at(
    windows: Iterable[DewarMaintenanceWindow],
    eval_timestamp_utc: str,
) -> MaintenanceResolution:
    """Convenience entry point: arbitrate a window bundle at an explicit time point."""
    return MaintenanceSchedule(windows).resolve(eval_timestamp_utc)


def compute_selection_fingerprint(
    generation_id: int,
    config_hash: str,
    excursions: Iterable[ThermalExcursionEvent],
    windows: Iterable[DewarMaintenanceWindow],
    rack_states: Iterable[ArbitratedRackState],
) -> str:
    """Fingerprint of every input that can change time-point selection filtering.

    Unlike the tombstone cache digest this intentionally excludes ``eval_timestamp_utc``
    (time is a query parameter) and includes full window timing/policy and box book slots,
    so a maintenance-rule update or a scanned-slot correction invalidates cached selection
    results even when ``(generation_id, config_hash)`` is unchanged.
    """
    exc_payload = sorted(
        (
            e.excursion_id,
            e.dewar_id,
            e.rack_id or "",
            e.zone,
            e.measured_temp_c,
            e.breach_threshold_c,
            e.detected_at_utc,
        )
        for e in excursions
    )
    win_payload = sorted(
        (_canonical_window_payload(w) for w in windows), key=lambda p: str(p[0])
    )
    box_payload = sorted(
        (
            s.box_id,
            s.dewar_id,
            s.rack_id,
            s.free_slots,
            s.is_quarantined,
            s.status_code,
        )
        for s in rack_states
    )
    payload = {
        "generation_id": generation_id,
        "config_hash": config_hash,
        "excursions": exc_payload,
        "windows": win_payload,
        "boxes": box_payload,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def compile_tombstone_mask(
    excursions: Iterable[ThermalExcursionEvent],
    windows: Iterable[DewarMaintenanceWindow],
    rack_states: Iterable[ArbitratedRackState],
    eval_timestamp_utc: str,
    generation_id: int,
    config_hash: str,
    zone_breach_overrides: dict[str, float] | None = None,
    schedule: MaintenanceSchedule | None = None,
) -> TombstoneMask:
    """Compile cascading dewar/rack/box tombstone mask for a specific generation and time."""
    excursion_list = list(excursions)
    window_list = list(windows)
    state_list = list(rack_states)

    schedule = schedule or MaintenanceSchedule(window_list)
    resolution = schedule.resolve(eval_timestamp_utc)
    overlaps = resolution.conflicts
    active = list(resolution.active_windows)

    masked_dewars: set[str] = set()
    masked_racks: set[str] = set()
    masked_boxes: set[str] = set()
    reasons: dict[str, str] = {}
    box_cause: dict[str, str] = {}

    # Thermal excursion sources, tracked separately from maintenance so each box gets one
    # deterministic primary isolation cause for the reconciliation statistics.
    thermal_dewars: set[str] = set()
    thermal_racks: set[str] = set()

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
                thermal_racks.add(exc.rack_id)
                reasons[exc.rack_id] = (
                    f"{exc.excursion_id}: {exc.measured_temp_c:.1f}C >= {effective_threshold:.1f}C ({exc.zone})"
                )
            else:
                masked_dewars.add(exc.dewar_id)
                thermal_dewars.add(exc.dewar_id)
                reasons[exc.dewar_id] = (
                    f"{exc.excursion_id}: {exc.measured_temp_c:.1f}C >= {effective_threshold:.1f}C ({exc.zone})"
                )

    # Winning active maintenance records at eval_epoch.  ALLOW_ONLY is the new-version
    # exemption policy: when it wins an overlap arbitration it lifts the old MASK_ALL closure.
    maintenance_targets: set[str] = set()
    maintenance_direct_boxes: set[str] = set()
    active_ids: list[str] = []
    for win in active:
        active_ids.append(win.window_id)
        if win.policy_mode == "ALLOW_ONLY":
            # Exemption record is still the single valid maintenance record (audited via
            # active_window_ids / effective_records) but imposes no isolation.
            reasons.setdefault(win.target_id, f"MAINTENANCE_EXEMPT:{win.window_id}:{win.reason}")
            continue
        if win.target_id.startswith("DEWAR-"):
            masked_dewars.add(win.target_id)
            maintenance_targets.add(win.target_id)
        elif win.target_id.startswith("RACK-"):
            masked_racks.add(win.target_id)
            maintenance_targets.add(win.target_id)
        else:
            masked_boxes.add(win.target_id)
            maintenance_direct_boxes.add(win.target_id)
            box_cause[win.target_id] = BLOCK_CAUSE_MAINTENANCE
        reasons.setdefault(win.target_id, f"MAINTENANCE:{win.window_id}:{win.reason}")

    # Cascade from dewar/rack/quarantine state down to box_id.  Cause precedence for a box
    # hit by multiple isolation sources: thermal safety > maintenance > quarantine.
    for st in state_list:
        parent_thermal = st.dewar_id in thermal_dewars or st.rack_id in thermal_racks
        parent_maintenance = st.dewar_id in maintenance_targets or st.rack_id in maintenance_targets
        if st.is_quarantined:
            masked_boxes.add(st.box_id)
            box_cause[st.box_id] = BLOCK_CAUSE_QUARANTINE
            reasons.setdefault(st.box_id, st.status_code)
        elif parent_thermal:
            masked_boxes.add(st.box_id)
            box_cause[st.box_id] = BLOCK_CAUSE_THERMAL
            parent_key = st.dewar_id if st.dewar_id in thermal_dewars else st.rack_id
            reasons.setdefault(st.box_id, f"CASCADE({parent_key})")
        elif parent_maintenance:
            masked_boxes.add(st.box_id)
            box_cause[st.box_id] = BLOCK_CAUSE_MAINTENANCE
            parent_key = st.dewar_id if st.dewar_id in maintenance_targets else st.rack_id
            reasons.setdefault(st.box_id, f"CASCADE({parent_key})")

    for box_id in maintenance_direct_boxes:
        masked_boxes.add(box_id)
        box_cause.setdefault(box_id, BLOCK_CAUSE_MAINTENANCE)

    for box_id in masked_boxes:
        box_cause.setdefault(box_id, BLOCK_CAUSE_OTHER)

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
        schedule_digest=schedule.digest,
        box_block_reasons=dict(sorted(box_cause.items())),
        effective_records=resolution.effective_records(),
    )


class GenerationTombstoneCache:
    """Maintains active generation-bound tombstone mask and invalidates on version changes."""

    def __init__(self) -> None:
        self._mask: TombstoneMask | None = None
        self._digest: str = ""
        self._invalidations = 0
        self._bound: dict[str, Any] | None = None
        self._selection_fingerprint = ""

    @property
    def current_mask(self) -> TombstoneMask | None:
        return self._mask

    @property
    def invalidations(self) -> int:
        return self._invalidations

    @property
    def selection_fingerprint(self) -> str:
        return self._selection_fingerprint

    @property
    def bound_windows(self) -> tuple[DewarMaintenanceWindow, ...]:
        if self._bound is None:
            return ()
        return tuple(self._bound["windows"])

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
        mask = compile_tombstone_mask(
            excursions=exc_list,
            windows=win_list,
            rack_states=st_list,
            eval_timestamp_utc=eval_timestamp_utc,
            generation_id=generation_id,
            config_hash=config_hash,
            zone_breach_overrides=zone_breach_overrides,
        )
        self._mask = mask
        # Retain the released inputs so selection queries can re-evaluate the SAME schedule
        # at arbitrary query time points without a new commit.
        self._bound = {
            "generation_id": generation_id,
            "config_hash": config_hash,
            "excursions": exc_list,
            "windows": win_list,
            "rack_states": st_list,
            "zone_breach_overrides": zone_breach_overrides,
        }
        self._selection_fingerprint = compute_selection_fingerprint(
            generation_id, config_hash, exc_list, win_list, st_list
        )
        return mask

    def compile_at(self, eval_timestamp_utc: str) -> TombstoneMask | None:
        """Recompile the bound released schedule at a query time point.

        Does not replace the release-anchor ``current_mask`` and does not count a cache
        invalidation: time-dependent evaluation is a read-only projection of one release.
        """
        if self._bound is None:
            return self._mask
        bound = self._bound
        return compile_tombstone_mask(
            excursions=bound["excursions"],
            windows=bound["windows"],
            rack_states=bound["rack_states"],
            eval_timestamp_utc=eval_timestamp_utc,
            generation_id=bound["generation_id"],
            config_hash=bound["config_hash"],
            zone_breach_overrides=bound["zone_breach_overrides"],
        )
