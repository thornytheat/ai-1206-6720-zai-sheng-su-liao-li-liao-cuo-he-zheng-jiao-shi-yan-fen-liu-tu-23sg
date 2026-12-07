"""Public data contracts for optimistic-locked experiment publishing and rollbacks."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from recycled_resin_ab.reject_breaker.contracts import RollbackVoucher


@dataclass(frozen=True)
class VersionWindowOverlap:
    """Marks two published versions of an experiment namespace with overlapping effective intervals."""

    namespace: str
    prior_version: int
    new_version: int
    overlap_start_utc: str
    overlap_end_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "namespace": self.namespace,
            "prior_version": self.prior_version,
            "new_version": self.new_version,
            "overlap_start_utc": self.overlap_start_utc,
            "overlap_end_utc": self.overlap_end_utc,
        }


@dataclass(frozen=True)
class ExperimentPublishResult:
    """Outcome of optimistic-locked namespace publish and config_hash propagation."""

    namespace: str
    previous_version: int
    version: int
    config_hash: str
    state: str
    effective_start_utc: str
    effective_end_utc: str
    has_window_overlap: bool
    overlapping_versions: list[VersionWindowOverlap] = field(default_factory=list)
    invalidated_modules: list[str] = field(default_factory=list)
    updated_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "namespace": self.namespace,
            "previous_version": self.previous_version,
            "version": self.version,
            "config_hash": self.config_hash,
            "state": self.state,
            "effective_start_utc": self.effective_start_utc,
            "effective_end_utc": self.effective_end_utc,
            "has_window_overlap": self.has_window_overlap,
            "overlapping_versions": [o.to_dict() for o in self.overlapping_versions],
            "invalidated_modules": list(self.invalidated_modules),
            "updated_utc": self.updated_utc,
        }


@dataclass(frozen=True)
class ExperimentRollbackResult:
    """Outcome of experiment circuit-trip or manual rollback with voucher and cache invalidation."""

    namespace: str
    experiment_id: str
    previous_version: int
    version: int
    config_hash: str
    voucher: RollbackVoucher
    invalidated_modules: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "namespace": self.namespace,
            "experiment_id": self.experiment_id,
            "previous_version": self.previous_version,
            "version": self.version,
            "config_hash": self.config_hash,
            "voucher": self.voucher.to_dict(),
            "invalidated_modules": list(self.invalidated_modules),
        }
