"""Pure-stdlib regularized incomplete gamma chi-square p-value and Welford variance engine."""

from __future__ import annotations

import math

from recycled_resin_ab.core import ValidationError

from .contracts import SrmDiagnostic, WelfordSnapshot


def _regularized_gamma_p(a: float, x: float) -> float:
    """Series expansion for lower regularized incomplete gamma P(a, x)."""
    if x <= 0.0:
        return 0.0
    gln = math.lgamma(a)
    ap = a
    summ = 1.0 / a
    delta = summ
    for _ in range(200):
        ap += 1.0
        delta *= x / ap
        summ += delta
        if abs(delta) < abs(summ) * 1e-13:
            break
    return summ * math.exp(-x + a * math.log(x) - gln)


def _regularized_gamma_q(a: float, x: float) -> float:
    """Modified Lentz continued fraction for upper regularized incomplete gamma Q(a, x)."""
    if x <= 0.0:
        return 1.0
    if x < a + 1.0:
        return max(0.0, min(1.0, 1.0 - _regularized_gamma_p(a, x)))
    gln = math.lgamma(a)
    tiny = 1e-30
    b = x + 1.0 - a
    c = 1.0 / tiny
    d = 1.0 / b if abs(b) > tiny else 1.0 / tiny
    h = d
    for i in range(1, 250):
        an = -i * (i - a)
        b += 2.0
        d = an * d + b
        if abs(d) < tiny:
            d = tiny
        c = b + an / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-13:
            break
    val = math.exp(-x + a * math.log(x) - gln) * h
    return max(0.0, min(1.0, val))


def chi_square_p_value(chi_square: float, df: int) -> float:
    """Compute exact right-tail p-value P(Chi2_df >= chi_square) via Q(df/2, chi2/2)."""
    if df <= 0 or chi_square <= 0.0:
        return 1.0
    return _regularized_gamma_q(0.5 * df, 0.5 * chi_square)


def compute_srm_diagnostic(
    observed_counts: list[int],
    expected_weights: list[float],
    alpha: float = 0.001,
    min_total_traffic: int = 30,
) -> SrmDiagnostic:
    """Evaluate Sample Ratio Mismatch safely across empty buckets and zero traffic."""
    if len(observed_counts) != len(expected_weights):
        raise ValidationError(
            "SRM_LENGTH_MISMATCH",
            "observed_counts and expected_weights must have equal length.",
        )
    if not observed_counts:
        return SrmDiagnostic(
            status="EMPTY_BUCKET_LIST",
            total_observed=0,
            degrees_of_freedom=0,
            chi_square=0.0,
            p_value=1.0,
            alpha=alpha,
            srm_detected=False,
            expected_counts=[],
        )
    if any(int(c) < 0 for c in observed_counts) or any(float(w) < 0.0 or not math.isfinite(float(w)) for w in expected_weights):
        raise ValidationError("INVALID_SRM_INPUT", "Counts must be >= 0 and weights finite >= 0.")

    total_obs = sum(int(c) for c in observed_counts)
    total_w = sum(float(w) for w in expected_weights)
    if total_w <= 0.0:
        raise ValidationError("ZERO_EXPECTED_WEIGHT", "Sum of expected_weights must be positive.")

    norm_weights = [float(w) / total_w for w in expected_weights]
    expected_counts = [total_obs * w for w in norm_weights]

    if total_obs == 0:
        return SrmDiagnostic(
            status="EMPTY_TRAFFIC",
            total_observed=0,
            degrees_of_freedom=max(0, len(observed_counts) - 1),
            chi_square=0.0,
            p_value=1.0,
            alpha=alpha,
            srm_detected=False,
            expected_counts=expected_counts,
        )

    if len(observed_counts) < 2:
        return SrmDiagnostic(
            status="SINGLE_BUCKET",
            total_observed=total_obs,
            degrees_of_freedom=0,
            chi_square=0.0,
            p_value=1.0,
            alpha=alpha,
            srm_detected=False,
            expected_counts=expected_counts,
        )

    chi2 = 0.0
    zero_expected_hit = False
    active_buckets = 0
    for obs, exp in zip(observed_counts, expected_counts):
        if exp <= 0.0:
            if obs > 0:
                zero_expected_hit = True
            continue
        active_buckets += 1
        diff = float(obs) - exp
        chi2 += (diff * diff) / exp

    if zero_expected_hit:
        return SrmDiagnostic(
            status="ZERO_EXPECTED_BUCKET_TRAFFIC",
            total_observed=total_obs,
            degrees_of_freedom=max(1, active_buckets - 1),
            chi_square=float("inf") if False else round(chi2, 6),
            p_value=0.0,
            alpha=alpha,
            srm_detected=True,
            expected_counts=expected_counts,
        )

    df = max(1, active_buckets - 1)
    p_val = chi_square_p_value(chi2, df)
    if total_obs < min_total_traffic:
        return SrmDiagnostic(
            status="INSUFFICIENT_TRAFFIC",
            total_observed=total_obs,
            degrees_of_freedom=df,
            chi_square=round(chi2, 6),
            p_value=round(p_val, 10),
            alpha=alpha,
            srm_detected=False,
            expected_counts=expected_counts,
        )

    return SrmDiagnostic(
        status="SRM_DETECTED" if p_val < alpha else "BALANCED",
        total_observed=total_obs,
        degrees_of_freedom=df,
        chi_square=round(chi2, 6),
        p_value=round(p_val, 10),
        alpha=alpha,
        srm_detected=p_val < alpha,
        expected_counts=expected_counts,
    )


class WelfordMonitor:
    """Single-pass Welford online mean/variance estimator immune to large-offset cancellation."""

    def __init__(self, eps: float = 1e-9) -> None:
        self.eps = float(eps)
        self.count = 0
        self.mean = 0.0
        self.m2 = 0.0

    def update(self, value: float) -> None:
        val = float(value)
        if not math.isfinite(val):
            raise ValidationError("NON_FINITE_RETURN_METRIC", f"Return metric must be finite, got {value}.")
        self.count += 1
        delta = val - self.mean
        self.mean += delta / self.count
        delta2 = val - self.mean
        self.m2 += delta * delta2

    def update_many(self, values: list[float]) -> None:
        for val in values:
            self.update(val)

    def snapshot(self, current_value: float) -> WelfordSnapshot:
        curr = float(current_value)
        if not math.isfinite(curr):
            raise ValidationError("NON_FINITE_RETURN_METRIC", "Current return rate must be finite.")
        if self.count == 0:
            return WelfordSnapshot(
                status="EMPTY_RETURN_STREAM",
                count=0,
                mean=0.0,
                sample_variance=0.0,
                safe_std=math.sqrt(self.eps),
                current_value=curr,
                z_score=0.0,
                zero_variance=True,
            )
        if self.count == 1:
            safe_std = math.sqrt(self.eps)
            return WelfordSnapshot(
                status="INSUFFICIENT_VARIANCE_SAMPLES",
                count=1,
                mean=self.mean,
                sample_variance=0.0,
                safe_std=safe_std,
                current_value=curr,
                z_score=0.0 if abs(curr - self.mean) <= 1e-12 else (curr - self.mean) / safe_std,
                zero_variance=True,
            )
        variance = max(0.0, self.m2 / (self.count - 1))
        safe_std = math.sqrt(variance + self.eps)
        z_score = (curr - self.mean) / safe_std
        zero_var = variance <= 1e-15
        return WelfordSnapshot(
            status="ZERO_VARIANCE_STREAM" if zero_var else "OK",
            count=self.count,
            mean=self.mean,
            sample_variance=variance,
            safe_std=safe_std,
            current_value=curr,
            z_score=z_score,
            zero_variance=zero_var,
        )
