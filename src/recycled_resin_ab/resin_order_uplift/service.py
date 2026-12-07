"""Service re-export for the ``resin_order_uplift`` vocabulary alias."""

from ..resin_order_feedback.service import ResinOrderFeedbackService

ResinOrderUpliftService = ResinOrderFeedbackService

__all__ = ["ResinOrderFeedbackService", "ResinOrderUpliftService"]
