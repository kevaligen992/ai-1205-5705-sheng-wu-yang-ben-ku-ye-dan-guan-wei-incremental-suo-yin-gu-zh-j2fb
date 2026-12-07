"""Thermal breach assessment and optimistic generation rollback execution."""

from __future__ import annotations

import hashlib
from typing import Iterable

from biobank_cryo_index.cryo_gen_committer.service import CryoGenCommitterService
from biobank_cryo_index.cryo_rack_ingest.contracts import ZONE_SPECS, ArbitratedRackState
from biobank_cryo_index.dewar_tombstone_map.contracts import ThermalExcursionEvent

from .contracts import ExcursionAssessment, RollbackOrder, RollbackRequest


def assess_thermal_excursions(
    excursions: Iterable[ThermalExcursionEvent],
    rack_states: Iterable[ArbitratedRackState],
) -> ExcursionAssessment:
    """Identify breaching thermal excursions and cascade to affected dewars/racks/boxes."""
    breaches: list[ThermalExcursionEvent] = []
    dewars: set[str] = set()
    racks: set[str] = set()

    for exc in excursions:
        spec = ZONE_SPECS.get(exc.zone)
        zone_limit = spec.excursion_breach_c if spec else exc.breach_threshold_c
        effective_limit = min(zone_limit, exc.breach_threshold_c)
        if exc.measured_temp_c >= effective_limit:
            breaches.append(exc)
            if exc.rack_id:
                racks.add(exc.rack_id)
            else:
                dewars.add(exc.dewar_id)

    affected_boxes = sorted(
        st.box_id
        for st in rack_states
        if st.dewar_id in dewars or st.rack_id in racks or st.is_quarantined
    )
    severity = "CRITICAL_BREACH" if breaches else "NOMINAL"
    return ExcursionAssessment(
        breach_detected=bool(breaches),
        breaching_excursions=tuple(breaches),
        compromised_dewars=tuple(sorted(dewars)),
        compromised_racks=tuple(sorted(racks)),
        affected_box_ids=tuple(affected_boxes),
        severity_summary=severity,
    )


def execute_thermal_abort(
    request: RollbackRequest,
    committer: CryoGenCommitterService,
) -> RollbackOrder:
    """Validate rollback generation lock, revert active pointer, and emit RollbackOrder."""
    active_gen = committer.get_active_generation_id()
    order_seed = f"{request.expected_active_generation}:{request.target_generation_id}:{request.abort_ts_utc}"
    order_id = "rb-" + hashlib.sha256(order_seed.encode("utf-8")).hexdigest()[:12]

    if active_gen != request.expected_active_generation:
        return RollbackOrder(
            order_id=order_id,
            accepted=False,
            status_code="STALE_ROLLBACK_REJECTED",
            from_generation_id=active_gen,
            to_generation_id=request.target_generation_id or 0,
            restored_config_hash="",
            evacuated_box_ids=(),
            tombstoned_dewars=(),
            propagated_modules=(),
            ledger_entry_id="",
            error_detail=(
                f"Expected active generation {request.expected_active_generation}, "
                f"but active generation is {active_gen}"
            ),
        )

    active_snap = committer.get_snapshot(active_gen)
    if active_snap is None:
        return RollbackOrder(
            order_id=order_id,
            accepted=False,
            status_code="ACTIVE_SNAPSHOT_MISSING",
            from_generation_id=active_gen,
            to_generation_id=0,
            restored_config_hash="",
            evacuated_box_ids=(),
            tombstoned_dewars=(),
            propagated_modules=(),
            ledger_entry_id="",
            error_detail=f"Active generation {active_gen} snapshot could not be loaded",
        )

    target_gen = request.target_generation_id
    if target_gen is None:
        target_gen = active_snap.parent_generation_id
    if target_gen < 1 or target_gen == active_gen:
        return RollbackOrder(
            order_id=order_id,
            accepted=False,
            status_code="NO_CLEAN_ANCESTOR_GENERATION",
            from_generation_id=active_gen,
            to_generation_id=target_gen,
            restored_config_hash="",
            evacuated_box_ids=(),
            tombstoned_dewars=(),
            propagated_modules=(),
            ledger_entry_id="",
            error_detail=f"Cannot revert from generation {active_gen} to {target_gen}",
        )

    assessment = assess_thermal_excursions(request.trigger_excursions, active_snap.rack_states)
    restore_res = committer.restore_generation_pointer(
        expected_active_generation=request.expected_active_generation,
        target_generation_id=target_gen,
        revert_ts_utc=request.abort_ts_utc,
        reason=request.reason,
        operator_id=request.operator_id,
        extra_excursions=assessment.breaching_excursions,
    )

    if not restore_res.accepted or restore_res.snapshot is None:
        return RollbackOrder(
            order_id=order_id,
            accepted=False,
            status_code=restore_res.status_code,
            from_generation_id=active_gen,
            to_generation_id=target_gen,
            restored_config_hash="",
            evacuated_box_ids=assessment.affected_box_ids,
            tombstoned_dewars=assessment.compromised_dewars,
            propagated_modules=(),
            ledger_entry_id="",
            error_detail=restore_res.error_detail,
        )

    prop = restore_res.propagation
    return RollbackOrder(
        order_id=order_id,
        accepted=True,
        status_code="ROLLBACK_COMPLETED",
        from_generation_id=active_gen,
        to_generation_id=target_gen,
        restored_config_hash=restore_res.snapshot.config_hash,
        evacuated_box_ids=assessment.affected_box_ids,
        tombstoned_dewars=assessment.compromised_dewars,
        propagated_modules=prop.propagated_modules if prop else (),
        ledger_entry_id=prop.ledger_entry_id if prop else "",
        metadata={
            "breach_detected": assessment.breach_detected,
            "compromised_racks": list(assessment.compromised_racks),
            "severity_summary": assessment.severity_summary,
        },
    )
