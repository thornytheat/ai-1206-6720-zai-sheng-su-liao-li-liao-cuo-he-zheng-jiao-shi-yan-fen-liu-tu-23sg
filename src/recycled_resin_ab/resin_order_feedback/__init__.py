"""Real-order callback feedback, idempotent ingestion, withdrawal tombstones, and gated gain evaluation.

Public facade: :class:`ResinOrderFeedbackService`.
"""

from .contracts import (
    DEFAULT_NAMESPACE,
    CallbackReceipt,
    GainEvaluationReport,
    VerdictSampleBundle,
    WithdrawalReceipt,
    infer_control_by_variant_name,
    parse_callback_payload,
    parse_withdrawal_payload,
)
from .gain_evaluator import compare_arms, evaluate_experiment, wilson_interval
from .readiness import (
    DEFAULT_READINESS_POLICY,
    STATUS_NOT_READY,
    STATUS_NO_DATA,
    STATUS_READY,
    evaluate_readiness,
    merge_policy,
)
from .service import ResinOrderFeedbackService

# Vocabulary aliases for callers that name the subsystem after its primary
# artifact (order callback) or its decision (gain evaluation). All alias the
# exact same implementation, so behavior and persistence are identical.
ResinOrderCallbackService = ResinOrderFeedbackService
OrderFeedbackService = ResinOrderFeedbackService
OrderCallbackService = ResinOrderFeedbackService
ResinGainEvaluationService = ResinOrderFeedbackService
GainEvaluationService = ResinOrderFeedbackService
ResinOrderUpliftService = ResinOrderFeedbackService
OrderUpliftService = ResinOrderFeedbackService

__all__ = [
    "DEFAULT_NAMESPACE",
    "DEFAULT_READINESS_POLICY",
    "STATUS_READY",
    "STATUS_NOT_READY",
    "STATUS_NO_DATA",
    "CallbackReceipt",
    "GainEvaluationReport",
    "VerdictSampleBundle",
    "WithdrawalReceipt",
    "ResinOrderFeedbackService",
    "ResinOrderCallbackService",
    "OrderFeedbackService",
    "OrderCallbackService",
    "ResinGainEvaluationService",
    "GainEvaluationService",
    "ResinOrderUpliftService",
    "OrderUpliftService",
    "evaluate_readiness",
    "merge_policy",
    "evaluate_experiment",
    "compare_arms",
    "wilson_interval",
    "parse_callback_payload",
    "parse_withdrawal_payload",
    "infer_control_by_variant_name",
]
