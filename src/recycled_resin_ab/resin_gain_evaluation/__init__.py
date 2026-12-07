"""Compatibility alias for :mod:`recycled_resin_ab.resin_order_feedback`.

Exposes the gated gain-evaluation vocabulary (system decides when uplift
results may be released).
"""

from ..resin_order_feedback import (
    DEFAULT_READINESS_POLICY,
    CallbackReceipt,
    GainEvaluationReport,
    GainEvaluationService,
    ResinGainEvaluationService,
    ResinOrderFeedbackService,
    VerdictSampleBundle,
    WithdrawalReceipt,
    evaluate_readiness,
    merge_policy,
)

__all__ = [
    "DEFAULT_READINESS_POLICY",
    "CallbackReceipt",
    "GainEvaluationReport",
    "GainEvaluationService",
    "ResinGainEvaluationService",
    "ResinOrderFeedbackService",
    "VerdictSampleBundle",
    "WithdrawalReceipt",
    "evaluate_readiness",
    "merge_policy",
]
