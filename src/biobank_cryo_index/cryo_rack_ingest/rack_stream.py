"""Deterministic rack-delta arbitration, slot conservation, and half-open window validation."""

from __future__ import annotations

import math
from collections import defaultdict
from typing import Iterable

from .contracts import (
    BOX_CAPACITIES,
    OP_PRECEDENCE,
    ZONE_SPECS,
    ArbitratedRackState,
    ConflictRecord,
    CryoZoneSpec,
    IngestBatchReport,
    MaintenanceInterval,
    RackDeltaEvent,
    RejectedDelta,
    parse_utc_epoch,
)


def is_in_half_open_temp(zone: str, temp_c: float, specs: dict[str, CryoZoneSpec] | None = None) -> bool:
    """Return True iff temp_c lies within [min_c, max_c) for the given cryo zone."""
    active_specs = specs or ZONE_SPECS
    spec = active_specs.get(zone)
    if spec is None or not math.isfinite(temp_c):
        return False
    return spec.min_c <= temp_c < spec.max_c


def is_in_half_open_window(ts_epoch: int, window: MaintenanceInterval) -> bool:
    """Half-open interval [start, end) membership; boundary end belongs to next window."""
    return window.start_epoch <= ts_epoch < window.end_epoch


def _arbitration_sort_key(event: RackDeltaEvent) -> tuple[int, int, int, str]:
    op_rank = OP_PRECEDENCE.get(event.op_type, 0)
    return (-event.rule_priority, -op_rank, -event.seq_no, event.event_id)


def _validate_event_integrity(
    event: RackDeltaEvent,
    zone_specs: dict[str, CryoZoneSpec],
) -> tuple[bool, str, str]:
    if event.zone not in zone_specs:
        return False, "UNKNOWN_CRYO_ZONE", f"Unsupported cryo zone: {event.zone}"
    if event.biosafety_level not in {1, 2, 3}:
        return False, "INVALID_BSL_LEVEL", f"Biosafety level must be 1..3, got {event.biosafety_level}"
    if event.box_format not in BOX_CAPACITIES:
        return False, "INVALID_BOX_FORMAT", f"Unsupported box format: {event.box_format}"
    if event.op_type not in OP_PRECEDENCE:
        return False, "UNKNOWN_OP_TYPE", f"Unsupported operation type: {event.op_type}"
    if not math.isfinite(event.temp_celsius):
        return False, "NON_FINITE_TEMP", "Temperature must be finite"
    if not event.thermal_signature or not all(math.isfinite(x) for x in event.thermal_signature):
        return False, "INVALID_THERMAL_VEC", "Thermal signature vector must contain finite numbers"
    if min(event.free_slots, event.occupied_slots, event.reserved_slots, event.quarantined_slots) < 0:
        return False, "NEGATIVE_SLOT_COUNT", "Slot counts cannot be negative"
    capacity = BOX_CAPACITIES[event.box_format]
    total = event.free_slots + event.occupied_slots + event.reserved_slots + event.quarantined_slots
    if total != capacity:
        return (
            False,
            "SLOT_CONSERVATION_MISMATCH",
            f"Sum of slots ({total}) != {event.box_format} capacity ({capacity})",
        )
    try:
        parse_utc_epoch(event.timestamp_utc)
    except ValueError as exc:
        return False, "INVALID_TIMESTAMP", f"Malformed timestamp {event.timestamp_utc}: {exc}"
    return True, "OK", ""


def _active_maintenance_for_event(
    event: RackDeltaEvent,
    windows: Iterable[MaintenanceInterval],
) -> MaintenanceInterval | None:
    ts_epoch = parse_utc_epoch(event.timestamp_utc)
    matched = [
        win
        for win in windows
        if win.target_id in {event.dewar_id, event.rack_id, event.box_id}
        and is_in_half_open_window(ts_epoch, win)
    ]
    if not matched:
        return None
    matched.sort(key=lambda w: (w.start_epoch, w.window_id))
    return matched[0]


def arbitrate_box_deltas(
    events: Iterable[RackDeltaEvent],
    maintenance_windows: Iterable[MaintenanceInterval] = (),
    zone_specs: dict[str, CryoZoneSpec] | None = None,
    generation_id: int = 0,
) -> IngestBatchReport:
    """Validate, deterministically arbitrate rule collisions, and build canonical box states."""
    specs = zone_specs or ZONE_SPECS
    windows_tuple = tuple(maintenance_windows)
    grouped: dict[str, list[RackDeltaEvent]] = defaultdict(list)
    rejected: list[RejectedDelta] = []

    for ev in events:
        ok, code, detail = _validate_event_integrity(ev, specs)
        if not ok:
            rejected.append(RejectedDelta(ev.event_id, ev.box_id, code, detail))
            continue
        grouped[ev.box_id].append(ev)

    accepted_states: list[ArbitratedRackState] = []
    quarantined_states: list[ArbitratedRackState] = []
    conflicts: list[ConflictRecord] = []
    zone_free_slots: dict[str, int] = defaultdict(int)

    for box_id in sorted(grouped):
        candidates = sorted(grouped[box_id], key=_arbitration_sort_key)
        winner = candidates[0]
        for loser in candidates[1:]:
            reason = (
                f"priority {winner.rule_priority} ({winner.op_type}) overrides "
                f"{loser.rule_priority} ({loser.op_type})"
            )
            conflicts.append(
                ConflictRecord(
                    box_id=box_id,
                    winning_event_id=winner.event_id,
                    winning_rule_id=winner.rule_id,
                    winning_priority=winner.rule_priority,
                    overridden_event_id=loser.event_id,
                    overridden_rule_id=loser.rule_id,
                    overridden_priority=loser.rule_priority,
                    arbitration_reason=reason,
                )
            )

        capacity = BOX_CAPACITIES[winner.box_format]
        temp_ok = is_in_half_open_temp(winner.zone, winner.temp_celsius, specs)
        active_win = _active_maintenance_for_event(winner, windows_tuple)
        quarantined = (winner.op_type == "QUARANTINE") or (not temp_ok) or (active_win is not None)

        if not temp_ok:
            status_code = "THERMAL_EXCURSION_BREACH"
        elif active_win is not None:
            status_code = f"MAINTENANCE_BLACKOUT:{active_win.window_id}"
        elif winner.op_type == "QUARANTINE":
            status_code = "EXPLICIT_QUARANTINE"
        else:
            status_code = "READY"

        if quarantined:
            free_slots = 0
            quarantined_slots = winner.free_slots + winner.quarantined_slots
            reserved_slots = winner.reserved_slots
            occupied_slots = winner.occupied_slots
        else:
            free_slots = winner.free_slots
            quarantined_slots = winner.quarantined_slots
            reserved_slots = winner.reserved_slots
            occupied_slots = winner.occupied_slots

        state = ArbitratedRackState(
            box_id=winner.box_id,
            dewar_id=winner.dewar_id,
            rack_id=winner.rack_id,
            zone=winner.zone,
            biosafety_level=winner.biosafety_level,
            box_format=winner.box_format,
            capacity=capacity,
            free_slots=free_slots,
            occupied_slots=occupied_slots,
            reserved_slots=reserved_slots,
            quarantined_slots=quarantined_slots,
            temp_celsius=winner.temp_celsius,
            is_quarantined=quarantined,
            status_code=status_code,
            specimen_tags=winner.specimen_tags,
            thermal_signature=winner.thermal_signature,
            winning_event_id=winner.event_id,
            winning_rule_id=winner.rule_id,
            updated_at_utc=winner.timestamp_utc,
        )
        if quarantined:
            quarantined_states.append(state)
        else:
            accepted_states.append(state)
            zone_free_slots[state.zone] += state.free_slots

    return IngestBatchReport(
        generation_id=generation_id,
        accepted_states=tuple(accepted_states),
        quarantined_states=tuple(quarantined_states),
        conflicts=tuple(conflicts),
        rejected=tuple(rejected),
        zone_free_slots=dict(sorted(zone_free_slots.items())),
    )
