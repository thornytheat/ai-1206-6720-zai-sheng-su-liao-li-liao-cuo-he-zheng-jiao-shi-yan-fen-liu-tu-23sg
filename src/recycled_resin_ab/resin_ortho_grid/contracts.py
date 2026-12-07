"""Public data contracts for orthogonal layer grids and priority arbitration."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class VariantAllocation:
    """Slot boundaries for a variant within an experiment's slot range."""

    variant_id: str
    weight: float
    is_control: bool
    slot_start: int
    slot_end: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "variant_id": self.variant_id,
            "weight": self.weight,
            "is_control": self.is_control,
            "slot_start": self.slot_start,
            "slot_end": self.slot_end,
        }


@dataclass(frozen=True)
class LayerAssignment:
    """Candidate match on a specific experiment layer before global priority arbitration."""

    experiment_id: str
    layer_id: str
    layer_type: str
    priority_rank: int
    bucket_id: int
    variant_id: str
    is_control: bool
    status: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "layer_id": self.layer_id,
            "layer_type": self.layer_type,
            "priority_rank": self.priority_rank,
            "bucket_id": self.bucket_id,
            "variant_id": self.variant_id,
            "is_control": self.is_control,
            "status": self.status,
        }


@dataclass(frozen=True)
class ArbitrationConflict:
    """Explicit record when multiple active rules/experiments compete for the same buyer."""

    winning_experiment_id: str
    suppressed_experiment_id: str
    winning_layer_type: str
    suppressed_layer_type: str
    conflict_reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "winning_experiment_id": self.winning_experiment_id,
            "suppressed_experiment_id": self.suppressed_experiment_id,
            "winning_layer_type": self.winning_layer_type,
            "suppressed_layer_type": self.suppressed_layer_type,
            "conflict_reason": self.conflict_reason,
        }


@dataclass(frozen=True)
class ArbitrationDecision:
    """Deterministic orthogonal/exclusive routing decision with conflict audit."""

    request_id: str
    buyer_id: str
    config_hash: str
    decision_status: str
    winning_assignment: LayerAssignment | None
    orthogonal_assignments: list[LayerAssignment] = field(default_factory=list)
    conflicts: list[ArbitrationConflict] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "buyer_id": self.buyer_id,
            "config_hash": self.config_hash,
            "decision_status": self.decision_status,
            "winning_assignment": self.winning_assignment.to_dict() if self.winning_assignment else None,
            "orthogonal_assignments": [item.to_dict() for item in self.orthogonal_assignments],
            "conflicts": [c.to_dict() for c in self.conflicts],
        }


@dataclass(frozen=True)
class OrthoGridSnapshot:
    """Compiled slot allocation table bound to a specific config_hash."""

    config_hash: str
    total_buckets: int
    experiment_allocations: dict[str, list[VariantAllocation]]
    from_cache: bool
