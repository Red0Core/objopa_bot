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
            wake_at = min(next_runs.values())
            expected = ", ".join(task.run.__name__ for task, planned in next_runs.items() if planned == wake_at)
            logger.info("Daily scheduler waits until {:%Y-%m-%d %H:%M:%S} (local time): {}", wake_at, expected)
            await asyncio.sleep(max(0, (wake_at - datetime.now()).total_seconds()))

            now = datetime.now()
            due = [task for task, planned in next_runs.items() if planned <= now]
            for task in due:
                next_runs[task] = _next_run(now, task.at)
                previous_run = running.get(task)
                name = task.run.__name__
                if previous_run is not None and not previous_run.done():
                    logger.info("Daily task is still running: {}", name)
                    continue
                logger.info("Starting daily task: {}", name)
                running[task] = asyncio.create_task(run_task(bot, task.run), name=name)
    finally:
        for task in running.values():
            task.cancel()
        await asyncio.gather(*running.values(), return_exceptions=True)
