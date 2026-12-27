import os

os.environ.setdefault("MALLOC_ARENA_MAX", "2")
os.environ.setdefault("PYTHONMALLOC", "malloc")
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")
os.environ.setdefault("NUMEXPR_NUM_THREADS", "1")

import asyncio
import sys
from collections.abc import Callable

from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.fsm.strategy import FSMStrategy

from core.config import REDIS_HOST, REDIS_PASSWORD, REDIS_PORT, REDIS_SSL, TOKEN_BOT
from core.logger import logger
from core.memory import AIOHTTP_CONNECTOR_LIMIT, start_memory_maintenance, trim_memory
from tg_bot.routers import setup_routers
from tg_bot.services.message_queue import MessageQueue
from tg_bot.services.telegram_albums import telegram_albums
from tg_bot.tasks.startup import BackgroundTasks


def _build_storage():
    try:
        from aiogram.fsm.storage.redis import DefaultKeyBuilder, RedisStorage

        scheme = "rediss" if REDIS_SSL else "redis"
        url = f"{scheme}://:{REDIS_PASSWORD}@{REDIS_HOST}:{REDIS_PORT}/1"
        storage = RedisStorage.from_url(url, key_builder=DefaultKeyBuilder(with_bot_id=True))
        logger.info("FSM storage: Redis")
        return storage
    except Exception as exc:
        from aiogram.fsm.storage.memory import MemoryStorage

        logger.warning(f"FSM Redis storage unavailable ({exc}), falling back to MemoryStorage")
        return MemoryStorage()


async def main():
    session = AiohttpSession(limit=AIOHTTP_CONNECTOR_LIMIT)
    bot = Bot(token=TOKEN_BOT, session=session)
    dp = Dispatcher(storage=_build_storage(), fsm_strategy=FSMStrategy.CHAT)
    MessageQueue(bot=bot)

    background = BackgroundTasks()
    setup_routers(dp)
    dp.startup.register(background.start)
    dp.startup.register(start_memory_maintenance)
    dp.shutdown.register(background.stop)

    try:
        await dp.start_polling(
            bot,
            allowed_updates=dp.resolve_used_update_types(),
        )
    finally:
        await telegram_albums.close()
        await background.stop()
        await bot.session.close()
        trim_memory()


def get_platform_loop_factory() -> Callable[[], asyncio.AbstractEventLoop]:
    """Choose the event loop used for polling and media subprocesses."""
    if sys.platform == "win32":
        return asyncio.ProactorEventLoop

    try:
        import uvloop
    except ImportError:
        return asyncio.SelectorEventLoop
    return uvloop.new_event_loop


if __name__ == "__main__":
    asyncio.run(main(), loop_factory=get_platform_loop_factory())
