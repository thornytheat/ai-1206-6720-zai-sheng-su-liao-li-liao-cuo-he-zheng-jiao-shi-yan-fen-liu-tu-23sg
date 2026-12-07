"""Join pinned verdicts with deduped active callbacks and compute arm gain.

Metric choices
---------------
* ``deal_conversion_rate`` (default): ``adopted deal callbacks / routing verdicts
  (exposures)`` per pinned arm. The verdict ledger is the immutable exposure
  base, so early arrival of treatment callbacks cannot inflate the denominator
  or the rate.
* ``labeled_positive_rate``: ``converted callback samples / adopted callback
  samples`` for integrations that report both deal and no-deal outcomes.

All attribution comes from the callback's pinned ``(experiment_id,
variant_id, is_control, config_hash)`` captured at ingestion from the verdict;
the evaluator never re-reads the *current* experiment config, which is what
makes late callbacks after rollback stay on the original exposed version.
"""

from __future__ import annotations

import math
import statistics
from datetime import timezone
from typing import Any

from .contracts import infer_control_by_variant_name, parse_iso_to_dt
from .readiness import evaluate_readiness


def normal_cdf_two_sided_p(z: float) -> float:
    """Two-sided p-value for a standard normal z score via erf."""
    return max(0.0, min(1.0, math.erfc(abs(z) / math.sqrt(2.0))))


def wilson_interval(successes: int, trials: int, alpha: float = 0.05) -> list[float] | None:
    """Wilson score interval for a binomial proportion; None when trials == 0.

    Inputs with ``successes > trials`` (e.g. several deal callbacks on one
    exposure) are not binomial counts; the proportion is clamped only for the
    interval arithmetic and the caller is expected to skip inferential tests.
    """
    if trials <= 0:
        return None
    successes = max(0, min(int(successes), int(trials)))
    z = _normal_quantile(1.0 - alpha / 2.0)
    p = successes / trials
    p = min(1.0, max(0.0, p))
    denom = 1.0 + z * z / trials
    center = (p + z * z / (2.0 * trials)) / denom
    variance_term = max(0.0, p * (1.0 - p) / trials + z * z / (4.0 * trials * trials))
    half = (z * math.sqrt(variance_term)) / denom
    return [round(max(0.0, center - half), 9), round(min(1.0, center + half), 9)]


def _normal_quantile(p: float) -> float:
    """Approximate inverse standard normal CDF (Acklam), sufficient for 95% CIs."""
    if p <= 0.0 or p >= 1.0:
        return float("inf") if p >= 1.0 else float("-inf")
    if p < 0.5:
        return -_normal_quantile(1.0 - p)
    a = [-3.969683028665376e+01, 2.209460984245205e+02, -2.759285104469687e+02,
         1.383577518672690e+02, -3.066479806614716e+01, 2.506628277459239e+00]
    b = [-5.447609879822406e+01, 1.615858368580409e+02, -1.556989798598866e+02,
         6.680131188771972e+01, -1.328068155288572e+01]
    c = [-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e+00,
         -2.549732539343734e+00, 4.374664141464968e+00, 2.938163982698783e+00]
    d = [7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e+00, 3.754408661907416e+00]
    q = p - 0.5
    if abs(q) <= 0.425:
        r = q * q
        num = (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q
        den = (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0)
        return num / den
    r = p if q > 0 else 1.0 - p
    r = math.sqrt(-math.log(r))
    num = (((((c[0] * r + c[1]) * r + c[2]) * r + c[3]) * r + c[4]) * r + c[5])
    den = (((d[0] * r + d[1]) * r + d[2]) * r + d[3]) * r + 1.0
    return num / den


def verdict_arm_is_control(verdict: dict[str, Any], role_map: dict[tuple[str, str, str], bool] | None = None) -> bool | None:
    """Classify the winning variant of a verdict using pinned config, verdict field, assignments, name."""
    exp_id = str(verdict.get("winning_experiment_id") or "")
    variant_id = str(verdict.get("winning_variant_id") or "")
    config_hash = str(verdict.get("config_hash") or "")
    if role_map is not None and (exp_id, config_hash, variant_id) in role_map:
        return bool(role_map[(exp_id, config_hash, variant_id)])
    if verdict.get("winning_is_control") is not None:
        return bool(verdict["winning_is_control"])
    for assignment in verdict.get("orthogonal_assignments", []) or []:
        if (
            str(assignment.get("experiment_id") or "") == exp_id
            and str(assignment.get("variant_id") or "") == variant_id
            and assignment.get("is_control") is not None
        ):
            return bool(assignment["is_control"])
    return infer_control_by_variant_name(variant_id)


def _median_lag_seconds(callback: dict[str, Any], verdict_by_id: dict[str, dict[str, Any]]) -> float | None:
    verdict = verdict_by_id.get(str(callback.get("verdict_id")))
    if verdict is None:
        return None
    exposed = parse_iso_to_dt(str(verdict.get("created_utc") or ""))
    reported = parse_iso_to_dt(str(callback.get("callback_utc") or callback.get("received_utc") or ""))
    if exposed is None or reported is None:
        return None
    delta = (reported - exposed).total_seconds()
    return max(0.0, delta)


def build_arm_stats(
    *,
    experiment_id: str,
    config_hash: str,
    variant_id: str,
    is_control: bool | None,
    exposure_verdicts: list[dict[str, Any]],
    arm_callbacks: list[dict[str, Any]],
    verdict_by_id: dict[str, dict[str, Any]],
    maturity_seconds: int,
    as_of_dt: Any,
) -> dict[str, Any]:
    """Aggregate one pinned ``(experiment, config_hash, variant)`` arm."""
    adopted = [c for c in arm_callbacks if c.get("status", "ACTIVE") == "ACTIVE"]
    withdrawn = [c for c in arm_callbacks if c.get("status") == "WITHDRAWN"]
    deal_callbacks = [c for c in adopted if bool(c.get("converted"))]
    deal_count = len(deal_callbacks)
    sample_count = len(adopted)
    exposure_count = len(exposure_verdicts)
    amount_sum = round(sum(float(c.get("deal_amount", 0.0) or 0.0) for c in deal_callbacks), 6)

    lags = [lag for c in adopted if (lag := _median_lag_seconds(c, verdict_by_id)) is not None]
    median_lag = round(statistics.median(lags), 3) if lags else None

    mature_count = exposure_count
    if maturity_seconds and maturity_seconds > 0 and as_of_dt is not None:
        mature_count = 0
        for verdict in exposure_verdicts:
            created = parse_iso_to_dt(str(verdict.get("created_utc") or ""))
            if created is None or (as_of_dt - created.astimezone(timezone.utc)).total_seconds() >= maturity_seconds:
                mature_count += 1

    return {
        "experiment_id": experiment_id,
        "config_hash": config_hash,
        "variant_id": variant_id,
        "arm_role": "control" if is_control is True else ("treatment" if is_control is False else "unknown"),
        "is_control": is_control,
        "exposure_count": exposure_count,
        "sample_count": sample_count,
        "deal_count": deal_count,
        "no_deal_count": sample_count - deal_count,
        "withdrawn_count": len(withdrawn),
        "conversion_rate": round(deal_count / exposure_count, 9) if exposure_count else None,
        "callback_coverage": round(sample_count / exposure_count, 9) if exposure_count else None,
        "labeled_positive_rate": round(deal_count / sample_count, 9) if sample_count else None,
        "deal_amount_sum": amount_sum,
        "avg_deal_amount": round(amount_sum / deal_count, 6) if deal_count else None,
        "amount_per_exposure": round(amount_sum / exposure_count, 6) if exposure_count else None,
        "median_callback_lag_seconds": median_lag,
        "mature_exposure_count": mature_count,
        "immature_exposure_count": exposure_count - mature_count,
    }


def _rate_and_denominator(arm: dict[str, Any], metric: str) -> tuple[float | None, int, int]:
    if metric == "labeled_positive_rate":
        n = int(arm.get("sample_count", 0))
        x = int(arm.get("deal_count", 0))
        return (x / n if n else None), n, x
    # Default: real deals over the immutable exposure base.
    n = int(arm.get("exposure_count", 0))
    x = int(arm.get("deal_count", 0))
    return (x / n if n else None), n, x


def compare_arms(
    control: dict[str, Any],
    treatment: dict[str, Any],
    policy: dict[str, Any],
    *,
    config_hash: str = "*",
) -> dict[str, Any]:
    """Compute uplift, two-proportion z test, and confidence intervals."""
    metric = str(policy.get("primary_metric", "deal_conversion_rate"))
    alpha = float(policy.get("alpha", 0.05))
    min_denom = int(policy.get("min_rate_denominator_for_test", 2))

    c_rate, c_n, c_x = _rate_and_denominator(control, metric)
    t_rate, t_n, t_x = _rate_and_denominator(treatment, metric)

    absolute_uplift = None
    relative_uplift = None
    if c_rate is not None and t_rate is not None:
        absolute_uplift = round(t_rate - c_rate, 9)
        if c_rate > 0:
            relative_uplift = round((t_rate - c_rate) / c_rate, 9)

    z_score = None
    p_value = None
    significant = False
    # Binomial two-proportion inference requires deal counts not to exceed the
    # rate denominator (one Bernoulli outcome per exposure/sample unit). When a
    # verdict carries multiple deal callbacks the metric is an intensity and we
    # report the raw uplift without a significance claim.
    binomial_valid = c_x <= c_n and t_x <= t_n
    if binomial_valid and c_n >= min_denom and t_n >= min_denom and c_n > 0 and t_n > 0:
        p_pool = (c_x + t_x) / (c_n + t_n) if (c_n + t_n) else 0.0
        se_pool = math.sqrt(max(0.0, p_pool * (1.0 - p_pool) * (1.0 / c_n + 1.0 / t_n)))
        if se_pool > 0:
            z_score = round((t_rate - c_rate) / se_pool, 6)  # type: ignore[operator]
            p_value = round(normal_cdf_two_sided_p(z_score), 9)
            significant = p_value < alpha

    c_ci = wilson_interval(c_x, c_n, alpha) if c_n else None
    t_ci = wilson_interval(t_x, t_n, alpha) if t_n else None
    uplift_ci = None
    if binomial_valid and c_rate is not None and t_rate is not None and c_n and t_n:
        se_diff = math.sqrt(
            max(0.0, c_rate * (1.0 - c_rate) / c_n + t_rate * (1.0 - t_rate) / t_n)
        )
        z95 = _normal_quantile(1.0 - alpha / 2.0)
        margin = z95 * se_diff
        uplift_ci = [round(absolute_uplift - margin, 9), round(absolute_uplift + margin, 9)]  # type: ignore[operator]

    if absolute_uplift is None:
        direction = "INCONCLUSIVE"
    elif significant and absolute_uplift > 0:
        direction = "POSITIVE"
    elif significant and absolute_uplift < 0:
        direction = "NEGATIVE"
    else:
        direction = "INCONCLUSIVE"

    return {
        "experiment_id": control.get("experiment_id"),
        "config_hash": config_hash,
        "primary_metric": metric,
        "control_variant_id": control.get("variant_id"),
        "treatment_variant_id": treatment.get("variant_id"),
        "control_rate": c_rate,
        "treatment_rate": t_rate,
        "absolute_uplift": absolute_uplift,
        "relative_uplift": relative_uplift,
        # Short vocabulary aliases for callers that name the effect "uplift".
        "uplift": absolute_uplift,
        "uplift_rate": relative_uplift,
        "lift": relative_uplift,
        "z_score": z_score,
        "p_value": p_value,
        "alpha": alpha,
        "significant": significant,
        "direction": direction,
        "confidence_interval_95": {
            "control_rate_wilson": c_ci,
            "treatment_rate_wilson": t_ci,
            "absolute_uplift_wald": uplift_ci,
        },
        "control_stats": {
            "variant_id": control.get("variant_id"),
            "is_control": control.get("is_control"),
            "exposure_count": control.get("exposure_count"),
            "sample_count": control.get("sample_count"),
            "deal_count": control.get("deal_count"),
            "rate_denominator": c_n,
            "deal_amount_sum": control.get("deal_amount_sum"),
        },
        "treatment_stats": {
            "variant_id": treatment.get("variant_id"),
            "is_control": treatment.get("is_control"),
            "exposure_count": treatment.get("exposure_count"),
            "sample_count": treatment.get("sample_count"),
            "deal_count": treatment.get("deal_count"),
            "rate_denominator": t_n,
            "deal_amount_sum": treatment.get("deal_amount_sum"),
        },
    }


def _speed_bias_warning(control_arm: dict[str, Any] | None, treatment_arm: dict[str, Any] | None, policy: dict[str, Any]) -> dict[str, Any]:
    """Advisory diagnostic: sharply different callback lag medians suggest arrival-speed skew."""
    ratio_warn = float(policy.get("speed_lag_ratio_warn", 5.0))
    c_lag = control_arm.get("median_callback_lag_seconds") if control_arm else None
    t_lag = treatment_arm.get("median_callback_lag_seconds") if treatment_arm else None
    ratio = None
    warning = False
    if c_lag is not None and t_lag is not None and c_lag > 0:
        ratio = round(t_lag / c_lag, 3)
        warning = ratio >= ratio_warn or ratio <= 1.0 / ratio_warn
    elif (c_lag or 0) == 0 and (t_lag or 0) > 0:
        ratio = float("inf")
        warning = True
    return {
        "control_median_lag_seconds": c_lag,
        "treatment_median_lag_seconds": t_lag,
        "lag_ratio_treatment_over_control": None if ratio == float("inf") else ratio,
        "warning": warning,
        "threshold_ratio": ratio_warn,
        "note": (
            "Callback arrival lag is strongly imbalanced; the readiness quorum and exposure "
            "denominator guard against counting callback speed as ranking lift."
            if warning
            else "Callback arrival lag is comparable across arms."
        ),
    }


def evaluate_experiment(
    *,
    experiment_id: str,
    verdicts: list[dict[str, Any]],
    callbacks: list[dict[str, Any]],
    policy: dict[str, Any],
    as_of_utc: str | None = None,
    as_of_dt: Any = None,
    control_variant_id: str | None = None,
    treatment_variant_id: str | None = None,
    config_hash_filter: str | None = None,
    role_map: dict[tuple[str, str, str], bool] | None = None,
) -> dict[str, Any]:
    """Build the full per-experiment evaluation: version arms, gate, comparisons."""
    verdict_by_id = {str(v.get("verdict_id")): v for v in verdicts if v.get("verdict_id")}
    maturity_seconds = int(policy.get("maturity_seconds", 0) or 0)

    exp_verdicts = [v for v in verdicts if str(v.get("winning_experiment_id") or "") == experiment_id]
    exp_callbacks = [c for c in callbacks if str(c.get("experiment_id") or "") == experiment_id]

    # ---- Per pinned version + variant arms (the version-faithful view) ----
    version_keys: dict[str, set[str]] = {}
    arm_index: dict[tuple[str, str, str], dict[str, Any]] = {}
    verdict_buckets: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    callback_buckets: dict[tuple[str, str, str], list[dict[str, Any]]] = {}

    for verdict in exp_verdicts:
        cfg = str(verdict.get("config_hash") or "")
        var = str(verdict.get("winning_variant_id") or "")
        if not var:
            continue
        if config_hash_filter and cfg != config_hash_filter:
            continue
        key = (experiment_id, cfg, var)
        verdict_buckets.setdefault(key, []).append(verdict)
        version_keys.setdefault(cfg, set()).add(var)

    for callback in exp_callbacks:
        cfg = str(callback.get("config_hash") or "")
        var = str(callback.get("variant_id") or "")
        if not var:
            continue
        if config_hash_filter and cfg != config_hash_filter:
            continue
        key = (experiment_id, cfg, var)
        callback_buckets.setdefault(key, []).append(callback)
        version_keys.setdefault(cfg, set()).add(var)

    all_keys = set(verdict_buckets) | set(callback_buckets)
    version_arms: dict[str, list[dict[str, Any]]] = {}
    for key in sorted(all_keys, key=lambda k: (k[1], k[2])):
        exp_id, cfg, var = key
        is_control = verdict_arm_is_control(
            verdict_buckets.get(key, [{}])[0] if verdict_buckets.get(key) else {"winning_experiment_id": exp_id, "config_hash": cfg, "winning_variant_id": var},
            role_map,
        )
        arm = build_arm_stats(
            experiment_id=exp_id,
            config_hash=cfg,
            variant_id=var,
            is_control=is_control,
            exposure_verdicts=verdict_buckets.get(key, []),
            arm_callbacks=callback_buckets.get(key, []),
            verdict_by_id=verdict_by_id,
            maturity_seconds=maturity_seconds,
            as_of_dt=as_of_dt,
        )
        arm_index[key] = arm
        version_arms.setdefault(cfg, []).append(arm)

    # ---- Pooled arms across pinned versions per variant (primary scope) ----
    pooled: dict[str, dict[str, Any]] = {}
    for (exp_id, cfg, var), arm in arm_index.items():
        if var not in pooled:
            pooled[var] = {
                "experiment_id": exp_id,
                "variant_id": var,
                "is_control": arm["is_control"],
                "arm_role": arm["arm_role"],
                "exposure_count": 0, "sample_count": 0, "deal_count": 0, "no_deal_count": 0,
                "withdrawn_count": 0, "deal_amount_sum": 0.0,
                "mature_exposure_count": 0, "immature_exposure_count": 0,
                "lag_samples": [],
                "by_config_hash": [],
            }
        pool = pooled[var]
        for count_key in ("exposure_count", "sample_count", "deal_count", "no_deal_count",
                          "withdrawn_count", "mature_exposure_count", "immature_exposure_count"):
            pool[count_key] += int(arm[count_key])
        pool["deal_amount_sum"] = round(pool["deal_amount_sum"] + float(arm["deal_amount_sum"]), 6)
        if arm["median_callback_lag_seconds"] is not None:
            pool["lag_samples"].append(arm["median_callback_lag_seconds"])
        pool["by_config_hash"].append({
            "config_hash": cfg,
            "exposure_count": arm["exposure_count"],
            "sample_count": arm["sample_count"],
            "deal_count": arm["deal_count"],
            "conversion_rate": arm["conversion_rate"],
            "withdrawn_count": arm["withdrawn_count"],
        })
        # Prefer an explicit control classification from any pinned version.
        if pool["is_control"] is None and arm["is_control"] is not None:
            pool["is_control"] = arm["is_control"]
            pool["arm_role"] = arm["arm_role"]

    pooled_arms: list[dict[str, Any]] = []
    for var, pool in pooled.items():
        lag = pool.pop("lag_samples", [])
        exposure = pool["exposure_count"]
        samples = pool["sample_count"]
        deals = pool["deal_count"]
        pool["conversion_rate"] = round(deals / exposure, 9) if exposure else None
        pool["callback_coverage"] = round(samples / exposure, 9) if exposure else None
        pool["labeled_positive_rate"] = round(deals / samples, 9) if samples else None
        pool["avg_deal_amount"] = round(pool["deal_amount_sum"] / deals, 6) if deals else None
        pool["amount_per_exposure"] = round(pool["deal_amount_sum"] / exposure, 6) if exposure else None
        pool["median_callback_lag_seconds"] = round(statistics.median(lag), 3) if lag else None
        pooled_arms.append(pool)
    pooled_arms.sort(key=lambda a: (a["arm_role"] != "control", a["variant_id"]))

    controls = [a for a in pooled_arms if a["arm_role"] == "control"]
    treatments = [a for a in pooled_arms if a["arm_role"] == "treatment"]
    unknown = [a for a in pooled_arms if a["arm_role"] == "unknown"]

    if control_variant_id:
        primary_controls = [a for a in controls if a["variant_id"] == control_variant_id] or controls
    else:
        primary_controls = controls or unknown
    if treatment_variant_id:
        primary_treatments = [a for a in treatments if a["variant_id"] == treatment_variant_id] or treatments
    else:
        primary_treatments = treatments or unknown

    gate_arms = primary_controls + primary_treatments
    readiness = evaluate_readiness(gate_arms, policy, as_of_utc=as_of_utc)

    comparisons: list[dict[str, Any]] = []
    primary_comparison: dict[str, Any] | None = None
    speed_guard: dict[str, Any] | None = None
    if readiness["ready"] and primary_controls and primary_treatments:
        control_arm = primary_controls[0]
        for treatment_arm in primary_treatments:
            comp = compare_arms(control_arm, treatment_arm, policy, config_hash=(config_hash_filter or "AGGREGATED"))
            comparisons.append(comp)
        primary_comparison = comparisons[0]
        speed_guard = _speed_bias_warning(control_arm, primary_treatments[0], policy)
    else:
        control_arm = primary_controls[0] if primary_controls else None
        treatment_arm = primary_treatments[0] if primary_treatments else None
        speed_guard = _speed_bias_warning(control_arm, treatment_arm, policy)

    # ---- Per-version breakdown with its own gate/comparison ----
    version_breakdown: list[dict[str, Any]] = []
    for cfg in sorted(version_arms):
        v_arms = sorted(version_arms[cfg], key=lambda a: (a["arm_role"] != "control", a["variant_id"]))
        v_controls = [a for a in v_arms if a["arm_role"] == "control"]
        v_treatments = [a for a in v_arms if a["arm_role"] == "treatment"]
        v_gate = evaluate_readiness(v_controls + v_treatments, policy, as_of_utc=as_of_utc)
        v_comparisons = []
        v_primary = None
        if v_gate["ready"] and v_controls and v_treatments:
            for t_arm in v_treatments:
                v_comparisons.append(compare_arms(v_controls[0], t_arm, policy, config_hash=cfg))
            v_primary = v_comparisons[0]
        version_breakdown.append({
            "config_hash": cfg,
            "ready": v_gate["ready"],
            "status": v_gate["status"],
            "readiness": v_gate,
            "arms": v_arms,
            "comparisons": v_comparisons,
            "comparison": v_primary,
        })

    return {
        "experiment_id": experiment_id,
        "config_hash": config_hash_filter,
        "ready": bool(readiness["ready"]),
        "status": readiness["status"],
        "released": bool(readiness["ready"]),
        "readiness": readiness,
        "arms": pooled_arms,
        "comparisons": comparisons,
        "comparison": primary_comparison,
        "speed_bias_guard": speed_guard,
        "version_breakdown": version_breakdown,
        "adopted_sample_ids": sorted(
            {str(c.get("sample_id") or c.get("callback_id")) for c in exp_callbacks if c.get("status", "ACTIVE") == "ACTIVE"}
        ),
    }
