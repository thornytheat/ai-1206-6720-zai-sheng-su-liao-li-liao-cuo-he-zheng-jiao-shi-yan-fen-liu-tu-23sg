"""Circuit-breaker finite state machine and rollback voucher generator."""

from __future__ import annotations

import hashlib
import json

from recycled_resin_ab.core import utc_now_iso
from recycled_resin_ab.resin_srm_stat.contracts import GuardStatisticalReport

from .contracts import BreakerEvaluation, BreakerPolicy, BreakerStateRecord, RollbackVoucher


def build_rollback_voucher(
    experiment_id: str,
    namespace: str,
    previous_version: int,
    new_version: int,
    config_hash: str,
    trigger_reason: str,
    fallback_arm: str,
    metrics: dict[str, object],
) -> RollbackVoucher:
    """Mint a deterministic rollback voucher bound to config_hash and trigger metrics."""
    issued = utc_now_iso()
    digest_seed = json.dumps(
        {
            "experiment_id": experiment_id,
            "namespace": namespace,
            "previous_version": previous_version,
            "new_version": new_version,
            "config_hash": config_hash,
            "trigger_reason": trigger_reason,
            "metrics": metrics,
        },
        sort_keys=True,
    )
    voucher_id = "VCH-" + hashlib.sha256(digest_seed.encode("utf-8")).hexdigest()[:16].upper()
    return RollbackVoucher(
        voucher_id=voucher_id,
        experiment_id=experiment_id,
        namespace=namespace,
        previous_version=previous_version,
        new_version=new_version,
        config_hash=config_hash,
        trigger_reason=trigger_reason,
        fallback_arm=fallback_arm,
        metrics=dict(metrics),
        issued_utc=issued,
    )


def evaluate_breaker_transition(
    current: BreakerStateRecord,
    stat_report: GuardStatisticalReport,
    policy: BreakerPolicy,
    namespace: str,
    namespace_version: int,
    fallback_arm: str = "control",
) -> tuple[BreakerStateRecord, BreakerEvaluation]:
    """Advance circuit-breaker FSM using SRM p-value, MFI return rate, and Welford z-score."""
    prev_state = current.state
    curr_rate = stat_report.welford.current_value
    p_val = stat_report.srm.p_value
    z_score = stat_report.welford.z_score

    reasons: list[str] = []
    severe_breach = False
    soft_breach = False

    if stat_report.srm.srm_detected:
        reasons.append("SRM_DRIFT_BREACH")
        severe_breach = True

    if curr_rate >= policy.mfi_return_rate_max:
        reasons.append("MFI_RETURN_SPIKE")
        severe_breach = True
    elif curr_rate >= policy.mfi_return_rate_warn:
        reasons.append("MFI_RETURN_WARNING")
        soft_breach = True

    if (
        not stat_report.welford.zero_variance
        and stat_report.welford.count >= policy.min_eval_samples
        and abs(z_score) >= policy.welford_z_threshold
        and curr_rate > stat_report.welford.mean
    ):
        reasons.append("WELFORD_RETURN_ANOMALY")
        soft_breach = True

    breach_streak = current.breach_streak
    new_state = prev_state
    tripped = False
    voucher: RollbackVoucher | None = None

    if prev_state in {"OPEN", "ROLLED_BACK"}:
        new_state = prev_state
        tripped = True
        if not reasons:
            reasons.append("BREAKER_ALREADY_OPEN")
    elif severe_breach:
        breach_streak += 1
        new_state = "OPEN"
        tripped = True
    elif soft_breach:
        breach_streak += 1
        if breach_streak >= policy.consecutive_breaches_to_open:
            new_state = "OPEN"
            tripped = True
        else:
            new_state = "HALF_OPEN"
    else:
        breach_streak = 0
        new_state = "CLOSED"

    if tripped and prev_state not in {"OPEN", "ROLLED_BACK"}:
        trigger_reason = "+".join(reasons) if reasons else "GUARD_TRIP"
        voucher = build_rollback_voucher(
            experiment_id=stat_report.experiment_id,
            namespace=namespace,
            previous_version=namespace_version,
            new_version=namespace_version + 1,
            config_hash=policy.config_hash,
            trigger_reason=trigger_reason,
            fallback_arm=fallback_arm,
            metrics={
                "p_value": p_val,
                "chi_square": stat_report.srm.chi_square,
                "current_return_rate": curr_rate,
                "welford_mean": stat_report.welford.mean,
                "welford_z_score": z_score,
            },
        )

    updated = BreakerStateRecord(
        experiment_id=stat_report.experiment_id,
        state=new_state,
        breach_streak=breach_streak,
        config_hash=policy.config_hash,
        last_p_value=p_val,
        last_return_rate=curr_rate,
        updated_utc=utc_now_iso(),
    )
    evaluation = BreakerEvaluation(
        experiment_id=stat_report.experiment_id,
        previous_state=prev_state,
        new_state=new_state,
        tripped=tripped,
        failover_to_control=new_state in {"OPEN", "ROLLED_BACK"},
        fallback_arm=fallback_arm,
        trigger_reasons=reasons,
        voucher=voucher,
        config_hash=policy.config_hash,
    )
    return updated, evaluation
