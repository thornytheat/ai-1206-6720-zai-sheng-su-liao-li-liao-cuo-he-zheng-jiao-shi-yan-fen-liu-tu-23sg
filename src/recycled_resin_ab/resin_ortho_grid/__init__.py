"""Orthogonal layer matrix, mutual-exclusion slot allocator, and priority arbitration."""

from .contracts import (
    ArbitrationConflict,
    ArbitrationDecision,
    LayerAssignment,
    OrthoGridSnapshot,
    VariantAllocation,
)
from .service import ResinOrthoGridService

__all__ = [
    "ArbitrationConflict",
    "ArbitrationDecision",
    "LayerAssignment",
    "OrthoGridSnapshot",
    "ResinOrthoGridService",
    "VariantAllocation",
]
