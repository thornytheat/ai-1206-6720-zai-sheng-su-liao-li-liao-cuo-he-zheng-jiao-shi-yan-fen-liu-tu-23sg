"""Public service facade for uplift calibration and Helmholtz OOD rejection."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from recycled_resin_ab.pellet_req_route.contracts import BuyerPelletRequest

from .contracts import CalibrationDiagnostics, UpliftCalibrationResult
from .energy_calibrator import (
    decimal_conserve_probabilities,
    evaluate_calibration_metrics,
    helmholtz_free_energy,
    shifted_logsumexp,
    stable_softmax,
)


class ResinUpliftCalService:
    """Calibrates uplift logits, validates probability unity, and screens OOD resin requests."""

    def __init__(self, guard_config: dict[str, Any]) -> None:
        self.temperature = float(guard_config.get("calibration_temperature", 1.65))
        self.energy_threshold = float(guard_config.get("helmholtz_energy_threshold", -2.15))
        self.decimal_quant = str(guard_config.get("decimal_quant", "0.000001"))
        self.basis_points_total = int(guard_config.get("basis_points_total", 10000))

    @classmethod
    def from_guard_file(cls, guard_path: str | Path) -> "ResinUpliftCalService":
        with Path(guard_path).open("r", encoding="utf-8") as handle:
            return cls(json.load(handle))

    def calibrate_request(self, request: BuyerPelletRequest) -> UpliftCalibrationResult:
        """Calibrate buyer request logits or provide neutral baseline distribution when omitted."""
        logits = list(request.raw_logits) if request.raw_logits else [2.2, 0.4, -0.8]
        lse = shifted_logsumexp([x / self.temperature for x in logits])
        energy = helmholtz_free_energy(logits, temperature=self.temperature)
        probs = stable_softmax(logits, temperature=self.temperature)
        dec_probs, dec_sum, quota_bps = decimal_conserve_probabilities(
            probs,
            quant=self.decimal_quant,
            total_bps=self.basis_points_total,
        )
        ood_rejected = energy > self.energy_threshold
        reason_code = "OOD_ENERGY_REJECTED" if ood_rejected else "CALIBRATED_IN_DIST"
        return UpliftCalibrationResult(
            request_id=request.request_id,
            temperature=self.temperature,
            logsumexp=round(lse, 8),
            helmholtz_energy=round(energy, 8),
            energy_threshold=self.energy_threshold,
            ood_rejected=ood_rejected,
            reason_code=reason_code,
            probabilities=[round(p, 8) for p in probs],
            decimal_probabilities=[str(d) for d in dec_probs],
            decimal_sum=str(dec_sum),
            quota_bps=quota_bps,
        )

    def evaluate_batch(
        self,
        logits_batch: list[list[float]],
        labels: list[int],
        temperature: float | None = None,
    ) -> CalibrationDiagnostics:
        temp = self.temperature if temperature is None else float(temperature)
        return evaluate_calibration_metrics(
            logits_batch=logits_batch,
            labels=labels,
            temperature=temp,
        )
