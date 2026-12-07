"""Contract re-exports for the ``resin_gain_evaluation`` vocabulary alias."""

from ..resin_order_feedback.contracts import (
    DEFAULT_NAMESPACE,
    CallbackReceipt,
    GainEvaluationReport,
    VerdictSampleBundle,
    WithdrawalReceipt,
)

__all__ = [
    "DEFAULT_NAMESPACE",
    "CallbackReceipt",
    "GainEvaluationReport",
    "VerdictSampleBundle",
    "WithdrawalReceipt",
]
