import os

from .manager import BudgetedContext

DEFAULT_TOKEN_BUDGET = 32000


def token_budget_from_environment(default: int | None = None) -> int:
    """Resolve the Web context budget without reading files during a turn."""

    value = os.getenv("TOY_HARNESS_CONTEXT_BUDGET")
    if value:
        try:
            parsed = int(value)
        except ValueError:
            parsed = 0
        if parsed > 0:
            return parsed
    return DEFAULT_TOKEN_BUDGET if default is None else default


def create_context_manager(settings=None, budget: int | None = None) -> BudgetedContext:
    if budget is not None:
        return BudgetedContext(budget)
    if settings is not None:
        candidate = getattr(getattr(settings, "agent", None), "token_budget", None)
        if isinstance(candidate, int) and not isinstance(candidate, bool) and candidate > 0:
            return BudgetedContext(candidate)
    return BudgetedContext(token_budget_from_environment())
