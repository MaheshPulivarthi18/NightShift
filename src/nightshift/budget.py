"""What is left to spend, asked before work starts. The gateway enforces the caps on every call (llm.py); this
says ahead of time that a cap will be hit, while there is still a choice."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import func, select

from nightshift.config import get_settings
from nightshift.db import Control, LLMCall, PRCheck, session_scope

LEAST = 0.25  # work that is under way still needs about this much: two typical PR checks, or a last review round


def day_start() -> datetime:
    """Caps count days and months in UTC."""
    return datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)


async def _spent(since: datetime) -> float:
    async with session_scope() as s:
        q = select(func.coalesce(func.sum(LLMCall.cost_usd), 0.0)).where(LLMCall.created_at >= since)
        return float((await s.execute(q)).scalar_one())


async def left() -> tuple[float, str]:
    """(USD left under the tighter of the daily and the monthly cap, that cap in words)."""
    settings, day = get_settings(), day_start()
    today = settings.daily_budget_usd - await _spent(day)
    month = settings.monthly_budget_usd - await _spent(day.replace(day=1))
    if month < today:
        return max(month, 0.0), f"this month (cap ${settings.monthly_budget_usd:.2f})"
    return max(today, 0.0), f"today (cap ${settings.daily_budget_usd:.2f}, resets at 00:00 UTC)"


async def auto_checks_left() -> float:
    """USD left today for PR checks the background sync starts by itself."""
    async with session_scope() as s:
        ours = select(PRCheck.run_id).where(PRCheck.auto)
        q = select(func.coalesce(func.sum(LLMCall.cost_usd), 0.0)).where(
            LLMCall.created_at >= day_start(), LLMCall.run_id.in_(ours)
        )
        spent = float((await s.execute(q)).scalar_one())
    return max(get_settings().auto_check_daily_budget_usd - spent, 0.0)


async def auto_checks_paused() -> str | None:
    """Why no automatic check should start now, or None. A check started without room would be cut short and
    saved as incomplete, when it can simply wait for the next day."""
    async with session_scope() as s:
        control = await s.get(Control, 1)
    if control is not None and control.killed:
        return "model calls are blocked"
    if await auto_checks_left() < LEAST:
        cap = get_settings().auto_check_daily_budget_usd
        return f"their ${cap:.2f} for today is used (NIGHTSHIFT_AUTO_CHECK_DAILY_BUDGET_USD); resets at 00:00 UTC"
    room, which = await left()
    return f"only ${room:.2f} is left {which}" if room < LEAST else None


async def run_warning(size: str, expected: float, spent: float) -> str | None:
    """Before a fix runs: does what it usually still costs fit in what is left? Warns, never blocks."""
    need = max(expected - spent, LEAST)
    room, which = await left()
    cap = get_settings().task_budget_usd
    if (own := max(cap - spent, 0.0)) < room:
        room, which = own, f"for this task (cap ${cap:.2f})"
    if need <= room:
        return None
    return (
        f"This {size or 'task'} fix may cost about ${need:.2f} more, and ${room:.2f} is left {which}. If it runs out, "
        "the run stops with its work saved, and you can continue it later."
    )
