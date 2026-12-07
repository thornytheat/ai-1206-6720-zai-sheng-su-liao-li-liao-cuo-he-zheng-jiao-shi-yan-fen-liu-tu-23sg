"""Numerically stable shifted LogSumExp/Softmax, Decimal probability conservation, and Helmholtz energy."""

from __future__ import annotations

import math
from decimal import Decimal, ROUND_HALF_UP

from recycled_resin_ab.core import ValidationError

from .contracts import CalibrationDiagnostics


def shifted_logsumexp(logits: list[float] | tuple[float, ...]) -> float:
    """Compute log(sum(exp(x_i))) without overflow/underflow via max-shift."""
    if not logits:
        raise ValidationError("EMPTY_LOGITS", "Logits sequence must be non-empty.")
    vals = [float(x) for x in logits]
    if any(not math.isfinite(x) for x in vals):
        raise ValidationError("NON_FINITE_LOGIT", "All logits must be finite floats.")
    m = max(vals)
    acc = sum(math.exp(x - m) for x in vals)
    return m + math.log(acc)


def stable_softmax(
    logits: list[float] | tuple[float, ...],
    temperature: float = 1.0,
) -> list[float]:
    """Compute temperature-scaled softmax immune to extreme positive/negative logits."""
    if temperature <= 0.0 or not math.isfinite(temperature):
        raise ValidationError("INVALID_TEMPERATURE", "Calibration temperature must be finite > 0.")
    scaled = [float(x) / temperature for x in logits]
    lse = shifted_logsumexp(scaled)
    probs = [math.exp(x - lse) for x in scaled]
    total = sum(probs)
    if total <= 0.0 or not math.isfinite(total):
        raise ValidationError("SOFTMAX_NUMERICAL_FAILURE", "Softmax normalization failed.")
    return [p / total for p in probs]


def decimal_conserve_probabilities(
    probs: list[float],
    quant: str = "0.000001",
    total_bps: int = 10000,
) -> tuple[list[Decimal], Decimal, list[int]]:
    """Quantize probabilities in Decimal with Hamilton remainder adjustment so sum == 1."""
    if not probs:
        raise ValidationError("EMPTY_PROBS", "Probability list cannot be empty.")
    q = Decimal(quant)
    scale_units = int((Decimal("1") / q).to_integral_value(rounding=ROUND_HALF_UP))
    raw_dec = [Decimal(str(p)) for p in probs]
    total_dec = sum(raw_dec, Decimal("0"))
    if total_dec <= Decimal("0"):
        raise ValidationError("ZERO_PROB_SUM", "Sum of probabilities must be positive.")

    norm_dec = [d / total_dec for d in raw_dec]
    scaled = [d * Decimal(scale_units) for d in norm_dec]
    floors = [int(val) for val in scaled]
    remainder = scale_units - sum(floors)
    order = sorted(
        range(len(probs)),
        key=lambda idx: (-(scaled[idx] - Decimal(floors[idx])), idx),
    )
    for idx in order[:remainder]:
        floors[idx] += 1
    quantized = [Decimal(units) * q for units in floors]
    dec_sum = sum(quantized, Decimal("0"))

    # Also compute basis-point quota conservation summing strictly to total_bps.
    bps_exact = [d * Decimal(total_bps) for d in norm_dec]
    bps_floors = [int(val) for val in bps_exact]
    bps_rem = total_bps - sum(bps_floors)
    bps_order = sorted(
        range(len(probs)),
        key=lambda idx: (-(bps_exact[idx] - Decimal(bps_floors[idx])), idx),
    )
    for idx in bps_order[:bps_rem]:
        bps_floors[idx] += 1

    return quantized, dec_sum, bps_floors


def helmholtz_free_energy(
    logits: list[float] | tuple[float, ...],
    temperature: float = 1.0,
) -> float:
    """Compute Helmholtz free energy E(x) = -T * log(sum(exp(z_i / T)))."""
    if temperature <= 0.0 or not math.isfinite(temperature):
        raise ValidationError("INVALID_TEMPERATURE", "Temperature must be finite > 0.")
    scaled = [float(x) / temperature for x in logits]
    return -temperature * shifted_logsumexp(scaled)


def evaluate_calibration_metrics(
    logits_batch: list[list[float]],
    labels: list[int],
    temperature: float = 1.65,
    num_bins: int = 10,
) -> CalibrationDiagnostics:
    """Compute raw vs calibrated ECE and imbalanced-safe precision/recall without 0/0 crashes."""
    if len(logits_batch) != len(labels):
        raise ValidationError("CALIBRATION_LENGTH_MISMATCH", "logits_batch and labels length mismatch.")
    if not logits_batch:
        return CalibrationDiagnostics(
            sample_count=0,
            positive_count=0,
            status="EMPTY_EVAL_BATCH",
            raw_ece=0.0,
            calibrated_ece=0.0,
            precision_at_half=None,
            recall_at_half=None,
            bin_counts=[0] * num_bins,
        )

    pos_count = sum(1 for y in labels if int(y) == 1)
    raw_confs = [stable_softmax(row, temperature=1.0)[0] for row in logits_batch]
    cal_confs = [stable_softmax(row, temperature=temperature)[0] for row in logits_batch]

    def _ece(confs: list[float]) -> tuple[float, list[int]]:
        bins_conf = [[] for _ in range(num_bins)]
        bins_acc = [[] for _ in range(num_bins)]
        for conf, y in zip(confs, labels):
            idx = min(num_bins - 1, max(0, int(conf * num_bins)))
            bins_conf[idx].append(conf)
            bins_acc[idx].append(1.0 if int(y) == 1 else 0.0)
        total_n = len(confs)
        ece_val = 0.0
        counts: list[int] = []
        for b_c, b_a in zip(bins_conf, bins_acc):
            counts.append(len(b_c))
            if not b_c:
                continue
            avg_conf = sum(b_c) / len(b_c)
            avg_acc = sum(b_a) / len(b_a)
            ece_val += (len(b_c) / total_n) * abs(avg_acc - avg_conf)
        return ece_val, counts

    raw_ece, _ = _ece(raw_confs)
    cal_ece, bin_counts = _ece(cal_confs)

    tp = sum(1 for c, y in zip(cal_confs, labels) if c >= 0.5 and int(y) == 1)
    fp = sum(1 for c, y in zip(cal_confs, labels) if c >= 0.5 and int(y) == 0)
    fn = sum(1 for c, y in zip(cal_confs, labels) if c < 0.5 and int(y) == 1)

    precision = (tp / (tp + fp)) if (tp + fp) > 0 else None
    recall = (tp / (tp + fn)) if (tp + fn) > 0 else None

    status = "OK"
    if pos_count == 0:
        status = "EMPTY_POSITIVE_CLASS"
    elif pos_count == len(labels):
        status = "ALL_POSITIVE_CLASS"

    return CalibrationDiagnostics(
        sample_count=len(labels),
        positive_count=pos_count,
        status=status,
        raw_ece=round(raw_ece, 8),
        calibrated_ece=round(cal_ece, 8),
        precision_at_half=round(precision, 6) if precision is not None else None,
        recall_at_half=round(recall, 6) if recall is not None else None,
        bin_counts=bin_counts,
    )
