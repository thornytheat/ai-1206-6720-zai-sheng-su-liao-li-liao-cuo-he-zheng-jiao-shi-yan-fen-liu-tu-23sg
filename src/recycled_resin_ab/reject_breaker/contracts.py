"""Public data contracts for the MFI return-rate and SRM circuit breaker."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class BreakerPolicy:
    """Threshold configuration bound to a config_hash."""

    config_hash: str
    mfi_return_rate_max: float
    mfi_return_rate_warn: float
    welford_z_threshold: float
    srm_alpha: float
    consecutive_breaches_to_open: int
    min_eval_samples: int


@dataclass
class BreakerStateRecord:
    """Mutable circuit-breaker FSM state for one experiment."""

    experiment_id: str
    state: str
    breach_streak: int
    config_hash: str
    last_p_value: float
    last_return_rate: float
    updated_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "state": self.state,
            "breach_streak": self.breach_streak,
            "config_hash": self.config_hash,
            "last_p_value": self.last_p_value,
            "last_return_rate": self.last_return_rate,
            "updated_utc": self.updated_utc,
        }


@dataclass(frozen=True)
class RollbackVoucher:
    """Cryptographically fingerprinted voucher certifying failover to control arm."""

    voucher_id: str
    experiment_id: str
    namespace: str
    previous_version: int
    new_version: int
    config_hash: str
    trigger_reason: str
    fallback_arm: str
    metrics: dict[str, Any]
    issued_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "voucher_id": self.voucher_id,
            "experiment_id": self.experiment_id,
            "namespace": self.namespace,
            "previous_version": self.previous_version,
            "new_version": self.new_version,
            "config_hash": self.config_hash,
            "trigger_reason": self.trigger_reason,
            "fallback_arm": self.fallback_arm,
            "metrics": dict(self.metrics),
            "issued_utc": self.issued_utc,
        }


@dataclass(frozen=True)
class BreakerEvaluation:
    """Outcome of evaluating an experiment against return-rate and SRM guardrails."""

    experiment_id: str
    previous_state: str
    new_state: str
    tripped: bool
    failover_to_control: bool
    fallback_arm: str
    trigger_reasons: list[str] = field(default_factory=list)
    voucher: RollbackVoucher | None = None
    config_hash: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "previous_state": self.previous_state,
            "new_state": self.new_state,
            "tripped": self.tripped,
            "failover_to_control": self.failover_to_control,
            "fallback_arm": self.fallback_arm,
            "trigger_reasons": list(self.trigger_reasons),
            "voucher": self.voucher.to_dict() if self.voucher else None,
            "config_hash": self.config_hash,
        }
