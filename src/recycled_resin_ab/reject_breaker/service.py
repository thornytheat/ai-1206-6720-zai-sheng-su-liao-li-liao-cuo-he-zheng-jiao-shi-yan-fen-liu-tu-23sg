"""Public service facade for MFI return-rate circuit breaker with config-hash cache invalidation."""

from __future__ import annotations

import threading
from typing import Any

from recycled_resin_ab.core import ConfigHashRegistry, utc_now_iso
from recycled_resin_ab.resin_srm_stat.contracts import GuardStatisticalReport

from .breaker_fsm import build_rollback_voucher, evaluate_breaker_transition
from .contracts import BreakerEvaluation, BreakerPolicy, BreakerStateRecord, RollbackVoucher


class RejectBreakerService:
    """Manages per-experiment circuit breaker state and config-hash-bound threshold caches."""

    def __init__(
        self,
        guard_config: dict[str, Any],
        registry: ConfigHashRegistry | None = None,
    ) -> None:
        self._guard_config = dict(guard_config)
        self._lock = threading.RLock()
        self._states: dict[str, BreakerStateRecord] = {}
        self._policy_cache: dict[str, BreakerPolicy] = {}
        self.invalidation_count = 0
        self.cache_hits = 0
        self.cache_misses = 0
        if registry is not None:
            registry.register_listener("reject_breaker", self.on_config_invalidated)

    def on_config_invalidated(self, previous_hash: str, new_hash: str, version: int) -> None:
        """Invalidate cached threshold policies and clear stale hash bindings on config change."""
        with self._lock:
            self._policy_cache.pop(previous_hash, None)
            self._policy_cache.clear()
            self.invalidation_count += 1

    def get_policy(self, config_hash: str) -> BreakerPolicy:
        with self._lock:
            if config_hash in self._policy_cache:
                self.cache_hits += 1
                return self._policy_cache[config_hash]
            self.cache_misses += 1
            policy = BreakerPolicy(
                config_hash=config_hash,
                mfi_return_rate_max=float(self._guard_config.get("mfi_return_rate_max", 0.045)),
                mfi_return_rate_warn=float(self._guard_config.get("mfi_return_rate_warn", 0.032)),
                welford_z_threshold=float(self._guard_config.get("welford_z_threshold", 3.0)),
                srm_alpha=float(self._guard_config.get("srm_alpha", 0.001)),
                consecutive_breaches_to_open=int(self._guard_config.get("consecutive_breaches_to_open", 2)),
                min_eval_samples=int(self._guard_config.get("min_eval_samples", 10)),
            )
            self._policy_cache[config_hash] = policy
            return policy

    def get_state(self, experiment_id: str, config_hash: str = "") -> BreakerStateRecord:
        with self._lock:
            if experiment_id not in self._states:
                self._states[experiment_id] = BreakerStateRecord(
                    experiment_id=experiment_id,
                    state="CLOSED",
                    breach_streak=0,
                    config_hash=config_hash,
                    last_p_value=1.0,
                    last_return_rate=0.0,
                    updated_utc=utc_now_iso(),
                )
            return self._states[experiment_id]

    def mark_rolled_back(
        self,
        experiment_id: str,
        namespace: str,
        previous_version: int,
        new_version: int,
        config_hash: str,
        trigger_reason: str,
        fallback_arm: str = "control",
        metrics: dict[str, Any] | None = None,
    ) -> RollbackVoucher:
        with self._lock:
            curr = self.get_state(experiment_id, config_hash)
            curr.state = "ROLLED_BACK"
            curr.config_hash = config_hash
            curr.updated_utc = utc_now_iso()
            return build_rollback_voucher(
                experiment_id=experiment_id,
                namespace=namespace,
                previous_version=previous_version,
                new_version=new_version,
                config_hash=config_hash,
                trigger_reason=trigger_reason,
                fallback_arm=fallback_arm,
                metrics=metrics or {},
            )

    def evaluate(
        self,
        stat_report: GuardStatisticalReport,
        config_hash: str,
        namespace: str = "recycled_resin_ab_q4",
        namespace_version: int = 1,
        fallback_arm: str = "control",
    ) -> BreakerEvaluation:
        with self._lock:
            policy = self.get_policy(config_hash)
            current = self.get_state(stat_report.experiment_id, config_hash)
            updated, evaluation = evaluate_breaker_transition(
                current=current,
                stat_report=stat_report,
                policy=policy,
                namespace=namespace,
                namespace_version=namespace_version,
                fallback_arm=fallback_arm,
            )
            self._states[stat_report.experiment_id] = updated
            return evaluation
