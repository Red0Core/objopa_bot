import asyncio

from aiogram import Bot

from core.config import MAIN_ACC
from tg_bot.redis_workers.base_notifications import poll_redis
from tg_bot.redis_workers.image_selection import poll_image_selection
from tg_bot.tasks.cbr import check_cbr_update
from tg_bot.tasks.daily import DAILY_TASKS
from tg_bot.tasks.downloads import purge_downloads_loop
from tg_bot.tasks.scheduler import run_daily_schedule, run_task
from tg_bot.tasks.stream_promotion import check_stream_promotion_prices


async def notify_startup(bot: Bot) -> None:
    await bot.send_message(MAIN_ACC, text="Бот стартовал и готов к работе!")


class BackgroundTasks:
    def __init__(self) -> None:
        self._tasks: list[asyncio.Task[None]] = []

    async def start(self, bot: Bot) -> None:
        if self._tasks:
            return
        self._tasks = [asyncio.create_task(run_daily_schedule(bot, DAILY_TASKS), name="daily-scheduler")]
        for job in (
            notify_startup,
            purge_downloads_loop,
            check_cbr_update,
            check_stream_promotion_prices,
            poll_redis,
            poll_image_selection,
        ):
            self._tasks.append(asyncio.create_task(run_task(bot, job), name=job.__name__))

    async def stop(self) -> None:
        tasks, self._tasks = self._tasks, []
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
