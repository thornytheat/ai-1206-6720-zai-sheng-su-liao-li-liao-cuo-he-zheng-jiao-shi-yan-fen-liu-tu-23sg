"""Public data contracts for uplift probability calibration and OOD energy screening."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class UpliftCalibrationResult:
    """Calibrated uplift probabilities, Decimal unity proof, and Helmholtz OOD verdict."""

    request_id: str
    temperature: float
    logsumexp: float
    helmholtz_energy: float
    energy_threshold: float
    ood_rejected: bool
    reason_code: str
    probabilities: list[float]
    decimal_probabilities: list[str]
    decimal_sum: str
    quota_bps: list[int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "temperature": self.temperature,
            "logsumexp": self.logsumexp,
            "helmholtz_energy": self.helmholtz_energy,
            "energy_threshold": self.energy_threshold,
            "ood_rejected": self.ood_rejected,
            "reason_code": self.reason_code,
            "probabilities": list(self.probabilities),
            "decimal_probabilities": list(self.decimal_probabilities),
            "decimal_sum": self.decimal_sum,
            "quota_bps": list(self.quota_bps),
        }


@dataclass(frozen=True)
class CalibrationDiagnostics:
    """Batch calibration ECE and class-imbalance metrics with empty-positive safety."""

    sample_count: int
    positive_count: int
    status: str
    raw_ece: float
    calibrated_ece: float
    precision_at_half: float | None
    recall_at_half: float | None
    bin_counts: list[int] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "sample_count": self.sample_count,
            "positive_count": self.positive_count,
            "status": self.status,
            "raw_ece": self.raw_ece,
            "calibrated_ece": self.calibrated_ece,
            "precision_at_half": self.precision_at_half,
            "recall_at_half": self.recall_at_half,
            "bin_counts": list(self.bin_counts),
        }
