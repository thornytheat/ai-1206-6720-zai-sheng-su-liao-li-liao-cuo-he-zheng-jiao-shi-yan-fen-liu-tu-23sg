"""Contract re-exports for the ``resin_order_callback`` vocabulary alias."""

from ..resin_order_feedback.contracts import (
    DEFAULT_NAMESPACE,
    CallbackReceipt,
    GainEvaluationReport,
    VerdictSampleBundle,
    WithdrawalReceipt,
    infer_control_by_variant_name,
    parse_callback_payload,
    parse_withdrawal_payload,
    sample_id_for_callback,
)

__all__ = [
    "DEFAULT_NAMESPACE",
    "CallbackReceipt",
    "GainEvaluationReport",
    "VerdictSampleBundle",
    "WithdrawalReceipt",
    "infer_control_by_variant_name",
    "parse_callback_payload",
    "parse_withdrawal_payload",
    "sample_id_for_callback",
]
