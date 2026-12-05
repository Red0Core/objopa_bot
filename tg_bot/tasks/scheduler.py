import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, time, timedelta

from aiogram import Bot

from core.logger import logger

type BotTask = Callable[[Bot], Awaitable[None]]


@dataclass(frozen=True)
class DailyTask:
    at: time
    run: BotTask
    enabled: bool = True


def _next_run(now: datetime, at: time, *, include_now: bool = False) -> datetime:
    planned = datetime.combine(now.date(), at)
    if planned < now or (planned == now and not include_now):
        return planned + timedelta(days=1)
    return planned


async def run_task(bot: Bot, task: BotTask) -> None:
    try:
        await task(bot)
    except Exception:
        logger.exception("Background task failed: {}", task.__name__)


async def run_daily_schedule(bot: Bot, tasks: tuple[DailyTask, ...]) -> None:
    """Wait for daily wall-clock times in the bot process's local timezone."""
    now = datetime.now()
    next_runs = {task: _next_run(now, task.at, include_now=True) for task in tasks if task.enabled}
    if not next_runs:
        return

    running: dict[DailyTask, asyncio.Task[None]] = {}
    try:
        while True:
            delay = (min(next_runs.values()) - datetime.now()).total_seconds()
            await asyncio.sleep(max(0, delay))
            now = datetime.now()
            for task, planned in next_runs.items():
                if planned > now:
                    continue
                next_runs[task] = _next_run(now, task.at)
                previous = running.get(task)
                if previous is None or previous.done():
                    running[task] = asyncio.create_task(run_task(bot, task.run), name=task.run.__name__)
    finally:
        for task in running.values():
            task.cancel()
        await asyncio.gather(*running.values(), return_exceptions=True)
