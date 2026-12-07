"""Deterministic readiness gate for real-order gain evaluation.

The gate exists to remove the callback-arrival-speed confound:

* A treatment-arm callback batch arriving first must **not** release an uplift
  result while the control arm has no quorum (that would count pipeline speed
  as ranking improvement).
* Waiting for *every* callback is unnecessary: once every compared arm has a
  minimum adopted sample quorum, a matching exposure base, and (optionally) a
  matured callback window, the system releases the evaluation.

The gate is a pure function over aggregated arm statistics so it is trivially
testable and replayable; the service owns persistence and joining.
"""

from __future__ import annotations

from typing import Any

from recycled_resin_ab.core import utc_now_iso

DEFAULT_READINESS_POLICY: dict[str, Any] = {
    # Minimum number of ADOPTED (active, non-withdrawn, deduped) callback
    # samples required in each compared arm (control and every treatment).
    "min_samples_per_arm": 2,
    # Minimum total adopted samples across the compared pair.
    "min_total_samples": 4,
    # Minimum routing verdicts (exposures) attributed to each arm.
    "min_exposures_per_arm": 1,
    # Minimum positive deal callbacks per arm for a stable rate comparison.
    "min_deals_per_arm": 1,
    # Require at least one control and one treatment arm in scope.
    "require_both_arms": True,
    # Optional hard cap on adopted-sample count ratio between arms. None disables.
    "max_arm_sample_ratio": None,
    # Callback maturation window in seconds after exposure; 0 disables the
    # maturity criterion (synchronous/test-friendly). When > 0, every arm must
    # have at least min_mature_exposure_ratio of its exposures older than the
    # window at the evaluation as-of instant.
    "maturity_seconds": 0,
    "min_mature_exposure_ratio": 1.0,
    # Statistical significance settings for the released comparison.
    "alpha": 0.05,
    "min_rate_denominator_for_test": 2,
    # Advisory arrival-lag speed-bias warning ratio (median lag treatment/control).
    "speed_lag_ratio_warn": 5.0,
    "primary_metric": "deal_conversion_rate",
}

# Criterion codes exposed in responses and reason lists.
CODE_MISSING_CONTROL_ARM = "MISSING_CONTROL_ARM"
CODE_MISSING_TREATMENT_ARM = "MISSING_TREATMENT_ARM"
CODE_SAMPLE_QUORUM = "ARM_SAMPLE_QUORUM_NOT_MET"
CODE_TOTAL_QUORUM = "TOTAL_SAMPLE_QUORUM_NOT_MET"
CODE_EXPOSURE_BASE = "ARM_EXPOSURE_BASE_NOT_MET"
CODE_DEAL_QUORUM = "ARM_DEAL_QUORUM_NOT_MET"
CODE_SAMPLE_IMBALANCE = "ARM_SAMPLE_COUNT_IMBALANCE"
CODE_CALLBACK_MATURITY = "CALLBACK_MATURITY_NOT_REACHED"

STATUS_READY = "READY"
STATUS_NOT_READY = "NOT_READY"
STATUS_NO_DATA = "NO_DATA"


def merge_policy(
    base: dict[str, Any] | None = None,
    overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Merge config-file policy with per-request overrides (None values ignored)."""
    policy = dict(DEFAULT_READINESS_POLICY)
    if base:
        for key, value in base.items():
            if value is not None:
                policy[key] = value
    if overrides:
        for key, value in overrides.items():
            if key in DEFAULT_READINESS_POLICY and value is not None:
                policy[key] = value
    return policy


def _criterion(
    code: str,
    name: str,
    required: Any,
    observed: Any,
    satisfied: bool,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "code": code,
        "name": name,
        "required": required,
        "observed": observed,
        "satisfied": bool(satisfied),
        "detail": detail or {},
    }


def evaluate_readiness(
    arm_stats: list[dict[str, Any]],
    policy: dict[str, Any],
    *,
    as_of_utc: str | None = None,
) -> dict[str, Any]:
    """Decide whether a gain evaluation may be released for the compared arms.

    ``arm_stats`` are serialized :class:`ArmGainStats` dicts for the control and
    treatment arms that participate in the primary comparison. Returns a
    serializable ReadinessDecision dict.
    """
    evaluated_utc = as_of_utc or utc_now_iso()
    criteria: list[dict[str, Any]] = []
    reason_codes: list[str] = []

    controls = [a for a in arm_stats if a.get("arm_role") == "control"]
    treatments = [a for a in arm_stats if a.get("arm_role") == "treatment"]
    compared = controls + treatments

    total_exposures = sum(int(a.get("exposure_count", 0)) for a in compared)
    total_samples = sum(int(a.get("sample_count", 0)) for a in compared)
    total_deals = sum(int(a.get("deal_count", 0)) for a in compared)

    # C1: both experiment and control arms present.
    has_control = len(controls) > 0
    has_treatment = len(treatments) > 0
    both_present = (has_control and has_treatment) or not bool(policy.get("require_both_arms", True))
    criteria.append(
        _criterion(
            "BOTH_ARMS_PRESENT",
            "Control and treatment arms both have pinned exposure assignments",
            {"control_arms": 1, "treatment_arms": 1},
            {"control_arms": len(controls), "treatment_arms": len(treatments)},
            both_present,
        )
    )
    if not has_control:
        reason_codes.append(CODE_MISSING_CONTROL_ARM)
    if not has_treatment:
        reason_codes.append(CODE_MISSING_TREATMENT_ARM)

    min_per_arm = int(policy.get("min_samples_per_arm", 2))
    min_exposures = int(policy.get("min_exposures_per_arm", 1))
    min_deals = int(policy.get("min_deals_per_arm", 1))
    min_total = int(policy.get("min_total_samples", 4))

    if compared:
        min_sample_observed = min(int(a.get("sample_count", 0)) for a in compared)
        min_exposure_observed = min(int(a.get("exposure_count", 0)) for a in compared)
        min_deal_observed = min(int(a.get("deal_count", 0)) for a in compared)
    else:
        min_sample_observed = min_exposure_observed = min_deal_observed = 0

    # C2: adopted sample quorum per arm.
    sample_quorum_ok = min_sample_observed >= min_per_arm
    criteria.append(
        _criterion(
            CODE_SAMPLE_QUORUM,
            "Every compared arm has enough adopted callback samples",
            {"min_samples_per_arm": min_per_arm},
            {"min_samples_per_arm_observed": min_sample_observed,
             "per_arm": {a.get("variant_id"): int(a.get("sample_count", 0)) for a in compared}},
            sample_quorum_ok,
        )
    )
    if not sample_quorum_ok:
        reason_codes.append(CODE_SAMPLE_QUORUM)

    # C3: total quorum.
    total_ok = total_samples >= min_total
    criteria.append(
        _criterion(
            CODE_TOTAL_QUORUM,
            "Total adopted samples across the comparison reach the quorum",
            {"min_total_samples": min_total},
            {"total_samples": total_samples},
            total_ok,
        )
    )
    if not total_ok:
        reason_codes.append(CODE_TOTAL_QUORUM)

    # C4: exposure base per arm (the verdict denominator must exist).
    exposure_ok = min_exposure_observed >= min_exposures
    criteria.append(
        _criterion(
            CODE_EXPOSURE_BASE,
            "Every arm has a matching routing-verdict exposure base",
            {"min_exposures_per_arm": min_exposures},
            {"min_exposures_per_arm_observed": min_exposure_observed,
             "per_arm": {a.get("variant_id"): int(a.get("exposure_count", 0)) for a in compared}},
            exposure_ok,
        )
    )
    if not exposure_ok:
        reason_codes.append(CODE_EXPOSURE_BASE)

    # C5: at least one positive deal per arm (rate comparison sanity).
    deal_ok = min_deal_observed >= min_deals
    criteria.append(
        _criterion(
            CODE_DEAL_QUORUM,
            "Every arm has enough real deal callbacks",
            {"min_deals_per_arm": min_deals},
            {"min_deals_per_arm_observed": min_deal_observed,
             "per_arm": {a.get("variant_id"): int(a.get("deal_count", 0)) for a in compared}},
            deal_ok,
        )
    )
    if not deal_ok:
        reason_codes.append(CODE_DEAL_QUORUM)

    # C6: optional sample-count balance cap (guards gross callback-pipeline skew).
    ratio_cap = policy.get("max_arm_sample_ratio")
    if ratio_cap is not None and compared:
        counts = [int(a.get("sample_count", 0)) for a in compared]
        lo, hi = min(counts), max(counts)
        ratio = (hi / lo) if lo > 0 else float("inf")
        imbalance_ok = ratio <= float(ratio_cap)
        criteria.append(
            _criterion(
                CODE_SAMPLE_IMBALANCE,
                "Adopted sample counts across arms stay within the balance cap",
                {"max_arm_sample_ratio": float(ratio_cap)},
                {"max_sample_count": hi, "min_sample_count": lo, "ratio": None if ratio == float("inf") else round(ratio, 4)},
                imbalance_ok,
            )
        )
        if not imbalance_ok:
            reason_codes.append(CODE_SAMPLE_IMBALANCE)

    # C7: optional maturation window for the exposure cohorts.
    maturity_seconds = int(policy.get("maturity_seconds", 0) or 0)
    if maturity_seconds > 0:
        min_ratio = float(policy.get("min_mature_exposure_ratio", 1.0))
        maturity_rows = []
        maturity_ok = True
        for arm in compared:
            exp = int(arm.get("exposure_count", 0))
            mature = int(arm.get("mature_exposure_count", exp))
            ratio = (mature / exp) if exp else 1.0
            row = {"variant_id": arm.get("variant_id"), "exposure_count": exp,
                   "mature_exposure_count": mature, "mature_ratio": round(ratio, 6)}
            maturity_rows.append(row)
            if ratio < min_ratio - 1e-9:
                maturity_ok = False
        criteria.append(
            _criterion(
                CODE_CALLBACK_MATURITY,
                "Exposure cohorts have aged past the callback maturation window",
                {"maturity_seconds": maturity_seconds, "min_mature_exposure_ratio": min_ratio,
                 "as_of_utc": evaluated_utc},
                {"arms": maturity_rows},
                maturity_ok,
            )
        )
        if not maturity_ok:
            reason_codes.append(CODE_CALLBACK_MATURITY)

    hard_criteria = [c for c in criteria]
    satisfied_count = sum(1 for c in hard_criteria if c["satisfied"])
    progress = round(satisfied_count / len(hard_criteria), 4) if hard_criteria else 0.0
    ready = all(c["satisfied"] for c in hard_criteria)

    if ready:
        status = STATUS_READY
    elif total_exposures == 0 and total_samples == 0:
        status = STATUS_NO_DATA
    else:
        status = STATUS_NOT_READY

    return {
        "ready": ready,
        "status": status,
        "released": ready,
        "reason_codes": reason_codes,
        "criteria": criteria,
        "progress": progress,
        "evaluated_utc": evaluated_utc,
        "policy": dict(policy),
        "totals": {
            "exposure_count": total_exposures,
            "sample_count": total_samples,
            "deal_count": total_deals,
            "control_arm_count": len(controls),
            "treatment_arm_count": len(treatments),
        },
    }
