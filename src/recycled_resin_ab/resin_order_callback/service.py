"""Service re-export for the ``resin_order_callback`` vocabulary alias."""

from ..resin_order_feedback.service import ResinOrderFeedbackService

ResinOrderCallbackService = ResinOrderFeedbackService
OrderCallbackService = ResinOrderFeedbackService
OrderFeedbackService = ResinOrderFeedbackService

__all__ = [
    "ResinOrderFeedbackService",
    "ResinOrderCallbackService",
    "OrderCallbackService",
    "OrderFeedbackService",
]
