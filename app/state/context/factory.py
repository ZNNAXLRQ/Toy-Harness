from .manager import BudgetedContext


def create_context_manager(settings):
    return BudgetedContext(settings.agent.token_budget)
