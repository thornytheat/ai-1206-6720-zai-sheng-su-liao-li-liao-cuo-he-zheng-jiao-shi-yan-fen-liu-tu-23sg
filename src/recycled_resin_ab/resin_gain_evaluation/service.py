"""Service re-export for the ``resin_gain_evaluation`` vocabulary alias."""

from ..resin_order_feedback.service import ResinOrderFeedbackService

ResinGainEvaluationService = ResinOrderFeedbackService
GainEvaluationService = ResinOrderFeedbackService
ResinOrderUpliftService = ResinOrderFeedbackService

__all__ = [
    "ResinOrderFeedbackService",
    "ResinGainEvaluationService",
    "GainEvaluationService",
    "ResinOrderUpliftService",
]
