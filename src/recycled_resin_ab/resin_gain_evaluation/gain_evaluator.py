"""Evaluator re-export for the ``resin_gain_evaluation`` vocabulary alias."""

from ..resin_order_feedback.gain_evaluator import compare_arms, evaluate_experiment, wilson_interval

__all__ = ["compare_arms", "evaluate_experiment", "wilson_interval"]
