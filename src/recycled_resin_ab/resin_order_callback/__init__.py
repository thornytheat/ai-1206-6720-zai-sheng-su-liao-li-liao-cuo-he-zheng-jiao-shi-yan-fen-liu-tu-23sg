"""Compatibility alias for :mod:`recycled_resin_ab.resin_order_feedback`.

The canonical implementation lives in ``resin_order_feedback``; this package
exposes the same service under the order-callback vocabulary.
"""

from ..resin_order_feedback import (
    DEFAULT_READINESS_POLICY,
    CallbackReceipt,
    GainEvaluationReport,
    OrderCallbackService,
    OrderFeedbackService,
    ResinOrderCallbackService,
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
    "OrderCallbackService",
    "OrderFeedbackService",
    "ResinOrderCallbackService",
    "ResinOrderFeedbackService",
    "VerdictSampleBundle",
    "WithdrawalReceipt",
    "evaluate_readiness",
    "merge_policy",
]
