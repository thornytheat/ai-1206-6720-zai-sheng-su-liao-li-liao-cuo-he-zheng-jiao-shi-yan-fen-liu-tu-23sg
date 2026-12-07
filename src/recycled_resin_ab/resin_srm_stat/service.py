"""Public service facade for SRM detection and Welford MFI return-rate monitoring."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .contracts import GuardStatisticalReport, SrmDiagnostic, WelfordSnapshot
from .srm_welford import WelfordMonitor, compute_srm_diagnostic


class ResinSrmStatService:
    """Evaluates experiment traffic ratio integrity and streaming MFI return-rate drift."""

    def __init__(self, guard_config: dict[str, Any]) -> None:
        self.srm_alpha = float(guard_config.get("srm_alpha", 0.001))
        self.srm_min_total_traffic = int(guard_config.get("srm_min_total_traffic", 30))
        self.welford_eps = float(guard_config.get("welford_eps", 1e-9))
        self.z_threshold = float(guard_config.get("welford_z_threshold", 3.0))

    @classmethod
    def from_guard_file(cls, guard_path: str | Path) -> "ResinSrmStatService":
        with Path(guard_path).open("r", encoding="utf-8") as handle:
            return cls(json.load(handle))

    def evaluate_srm(
        self,
        observed_counts: list[int],
        expected_weights: list[float],
    ) -> SrmDiagnostic:
        return compute_srm_diagnostic(
            observed_counts=observed_counts,
            expected_weights=expected_weights,
            alpha=self.srm_alpha,
            min_total_traffic=self.srm_min_total_traffic,
        )

    def evaluate_welford(
        self,
        historical_rates: list[float],
        current_rate: float,
    ) -> WelfordSnapshot:
        monitor = WelfordMonitor(eps=self.welford_eps)
        monitor.update_many(historical_rates)
        return monitor.snapshot(current_rate)

    def evaluate_window(
        self,
        experiment_id: str,
        observed_counts: list[int],
        expected_weights: list[float],
        mfi_return_rates: list[float],
        current_return_rate: float,
    ) -> GuardStatisticalReport:
        srm = self.evaluate_srm(observed_counts, expected_weights)
        welford = self.evaluate_welford(mfi_return_rates, current_return_rate)
        flags: list[str] = []
        if srm.srm_detected:
            flags.append("SRM_RATIO_MISMATCH")
        if srm.status in {"EMPTY_TRAFFIC", "INSUFFICIENT_TRAFFIC", "EMPTY_BUCKET_LIST"}:
            flags.append(srm.status)
        if welford.zero_variance and welford.count >= 2:
            flags.append("ZERO_VARIANCE_HISTORY")
        if not welford.zero_variance and abs(welford.z_score) >= self.z_threshold:
            flags.append("WELFORD_Z_SPIKE")
        return GuardStatisticalReport(
            experiment_id=experiment_id,
            srm=srm,
            welford=welford,
            anomaly_flags=flags,
        )
