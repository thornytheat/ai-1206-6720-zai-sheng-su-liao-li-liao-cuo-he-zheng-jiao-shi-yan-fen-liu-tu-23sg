"""Public data contracts for SRM chi-square detection and Welford MFI monitoring."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class SrmDiagnostic:
    """Result of chi-square Sample Ratio Mismatch evaluation."""

    status: str
    total_observed: int
    degrees_of_freedom: int
    chi_square: float
    p_value: float
    alpha: float
    srm_detected: bool
    expected_counts: list[float]

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "total_observed": self.total_observed,
            "degrees_of_freedom": self.degrees_of_freedom,
            "chi_square": self.chi_square,
            "p_value": self.p_value,
            "alpha": self.alpha,
            "srm_detected": self.srm_detected,
            "expected_counts": list(self.expected_counts),
        }


@dataclass(frozen=True)
class WelfordSnapshot:
    """Result of single-pass Welford streaming variance and z-score check."""

    status: str
    count: int
    mean: float
    sample_variance: float
    safe_std: float
    current_value: float
    z_score: float
    zero_variance: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "count": self.count,
            "mean": self.mean,
            "sample_variance": self.sample_variance,
            "safe_std": self.safe_std,
            "current_value": self.current_value,
            "z_score": self.z_score,
            "zero_variance": self.zero_variance,
        }


@dataclass(frozen=True)
class GuardStatisticalReport:
    """Combined SRM and Welford MFI return-rate statistical evaluation."""

    experiment_id: str
    srm: SrmDiagnostic
    welford: WelfordSnapshot
    anomaly_flags: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "srm": self.srm.to_dict(),
            "welford": self.welford.to_dict(),
            "anomaly_flags": list(self.anomaly_flags),
        }
