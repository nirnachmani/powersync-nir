"""Map the Home Assistant goal selector onto the existing optimizer flags."""

from .const import (
    BATTERY_GOAL_COST_NEUTRAL,
    BATTERY_GOAL_OPTIONS,
    BATTERY_GOAL_PROFIT_MAX,
    BATTERY_GOAL_STANDARD,
    CONF_BATTERY_GOAL,
    CONF_COST_NEUTRAL_ENABLED,
    CONF_PROFIT_MAX_ENABLED,
)


def battery_goal_from_flags(profit_max, cost_neutral) -> str:
    """Cost Neutral wins if both legacy flags are set."""
    if cost_neutral:
        return BATTERY_GOAL_COST_NEUTRAL
    if profit_max:
        return BATTERY_GOAL_PROFIT_MAX
    return BATTERY_GOAL_STANDARD


def battery_goal_flags(user_input) -> tuple[bool, bool]:
    """Return (Profit Max, Cost Neutral) without storing a new field."""
    goal = user_input.get(CONF_BATTERY_GOAL)
    if goal not in BATTERY_GOAL_OPTIONS:
        goal = battery_goal_from_flags(
            user_input.get(CONF_PROFIT_MAX_ENABLED),
            user_input.get(CONF_COST_NEUTRAL_ENABLED),
        )
    return goal == BATTERY_GOAL_PROFIT_MAX, goal == BATTERY_GOAL_COST_NEUTRAL
