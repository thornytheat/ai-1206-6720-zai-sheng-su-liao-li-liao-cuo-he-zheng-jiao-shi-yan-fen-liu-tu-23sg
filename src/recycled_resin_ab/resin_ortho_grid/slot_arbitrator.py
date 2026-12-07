"""Order-invariant priority arbitration and Hamilton largest-remainder slot partitioning."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from recycled_resin_ab.core import ValidationError

from .contracts import (
    ArbitrationConflict,
    ArbitrationDecision,
    LayerAssignment,
    VariantAllocation,
)

DEFAULT_PRIORITY_RANKS: dict[str, int] = {
    "safety_holdback": 400,
    "exclusive_domain": 300,
    "orthogonal_layer": 200,
    "baseline": 100,
}


def allocate_variant_slots(
    variants: list[dict[str, Any]],
    slot_start: int,
    slot_end: int,
) -> list[VariantAllocation]:
    """Partition [slot_start, slot_end) across variants using Hamilton largest-remainder method."""
    if slot_end <= slot_start:
        raise ValidationError("INVALID_SLOT_SPAN", f"Slot span [{slot_start}, {slot_end}) must be non-empty.")
    if not variants:
        raise ValidationError("EMPTY_VARIANTS", "Experiment must declare at least one variant.")

    span = slot_end - slot_start
    weights = [Decimal(str(v.get("weight", 0.0))) for v in variants]
    total_weight = sum(weights, Decimal("0"))
    if total_weight <= Decimal("0"):
        raise ValidationError("ZERO_VARIANT_WEIGHT", "Total variant weight must be positive.")

    exact_shares = [(w / total_weight) * Decimal(span) for w in weights]
    floors = [int(share) for share in exact_shares]
    remainder = span - sum(floors)

    order = sorted(
        range(len(variants)),
        key=lambda idx: (-(exact_shares[idx] - Decimal(floors[idx])), str(variants[idx]["variant_id"])),
    )
    for idx in order[:remainder]:
        floors[idx] += 1

    allocations: list[VariantAllocation] = []
    cursor = slot_start
    for idx, var in enumerate(variants):
        width = floors[idx]
        allocations.append(
            VariantAllocation(
                variant_id=str(var["variant_id"]),
                weight=float(weights[idx] / total_weight),
                is_control=bool(var.get("is_control", False)),
                slot_start=cursor,
                slot_end=cursor + width,
            )
        )
        cursor += width
    return allocations


def resolve_variant_for_bucket(allocations: list[VariantAllocation], bucket_id: int) -> VariantAllocation | None:
    """Locate the variant holding bucket_id inside [slot_start, slot_end)."""
    for alloc in allocations:
        if alloc.slot_start <= bucket_id < alloc.slot_end:
            return alloc
    return None


def arbitrate_candidates(
    request_id: str,
    buyer_id: str,
    config_hash: str,
    candidates: list[LayerAssignment],
    priority_ranks: dict[str, int] | None = None,
) -> ArbitrationDecision:
    """Resolve multi-rule matches deterministically regardless of candidate list ordering."""
    ranks = priority_ranks or DEFAULT_PRIORITY_RANKS
    if not candidates:
        return ArbitrationDecision(
            request_id=request_id,
            buyer_id=buyer_id,
            config_hash=config_hash,
            decision_status="BASELINE_FALLBACK",
            winning_assignment=None,
            orthogonal_assignments=[],
            conflicts=[],
        )

    # Sort canonically by (-priority_rank, layer_id, experiment_id, variant_id) for strict order invariance.
    ordered = sorted(
        candidates,
        key=lambda item: (
            -int(ranks.get(item.layer_type, item.priority_rank)),
            item.layer_id,
            item.experiment_id,
            item.variant_id,
        ),
    )
    winner = ordered[0]
    conflicts: list[ArbitrationConflict] = []
    orthogonal_active: list[LayerAssignment] = []

    if winner.layer_type in {"safety_holdback", "exclusive_domain"}:
        reason = (
            "SAFETY_HOLDBACK_PREEMPTION"
            if winner.layer_type == "safety_holdback"
            else "EXCLUSIVE_DOMAIN_MUTEX"
        )
        for other in ordered[1:]:
            conflicts.append(
                ArbitrationConflict(
                    winning_experiment_id=winner.experiment_id,
                    suppressed_experiment_id=other.experiment_id,
                    winning_layer_type=winner.layer_type,
                    suppressed_layer_type=other.layer_type,
                    conflict_reason=reason,
                )
            )
        status = "HOLDBACK_PREEMPTED" if winner.layer_type == "safety_holdback" else "EXCLUSIVE_ASSIGNED"
        return ArbitrationDecision(
            request_id=request_id,
            buyer_id=buyer_id,
            config_hash=config_hash,
            decision_status=status,
            winning_assignment=winner,
            orthogonal_assignments=[],
            conflicts=conflicts,
        )

    # Orthogonal layers: only one winner per layer_id, multiple distinct orthogonal layers co-exist.
    seen_layers: dict[str, LayerAssignment] = {}
    for item in ordered:
        if item.layer_id not in seen_layers:
            seen_layers[item.layer_id] = item
            orthogonal_active.append(item)
        else:
            layer_winner = seen_layers[item.layer_id]
            conflicts.append(
                ArbitrationConflict(
                    winning_experiment_id=layer_winner.experiment_id,
                    suppressed_experiment_id=item.experiment_id,
                    winning_layer_type=layer_winner.layer_type,
                    suppressed_layer_type=item.layer_type,
                    conflict_reason="SAME_LAYER_SLOT_COLLISION",
                )
            )

    return ArbitrationDecision(
        request_id=request_id,
        buyer_id=buyer_id,
        config_hash=config_hash,
        decision_status="ORTHOGONAL_MULTI_LAYER" if len(orthogonal_active) > 1 else "ORTHOGONAL_SINGLE",
        winning_assignment=orthogonal_active[0],
        orthogonal_assignments=orthogonal_active,
        conflicts=conflicts,
    )
