import asyncio
from datetime import time

from core.config import OBZHORA_CHAT_ID
from core.logger import logger
from tg_bot.routers.day_tracker import send_daily_message
from tg_bot.services.horoscope_mail_ru import format_horoscope, get_horoscope_mail_ru
from tg_bot.tasks.downloads import cleanup_downloads
from tg_bot.tasks.scheduler import DailyTask


async def send_daily_horoscope_for_brothers(bot):
    zodiac_map = {"taurus": "телец", "pisces": "рыбы", "libra": "весы"}
    # Для каждого знака получаем ежедневный гороскоп и рейтинг финансов из страницы prediction
    try:
        for zodiac_eng, zodiac_ru in zodiac_map.items():
            message = format_horoscope(await get_horoscope_mail_ru(zodiac_eng))
            await bot.send_message(OBZHORA_CHAT_ID, message)
            logger.info(f"Отправляем еждедневные гороскопы в чат {OBZHORA_CHAT_ID} для {zodiac_ru}")
            await asyncio.sleep(2)
    except Exception as e:
        logger.error(f"Ошибка при отправке ежедневного гороскопа в чат {OBZHORA_CHAT_ID}: {e}")


DAILY_TASKS = (
    DailyTask(time(3), cleanup_downloads),
    DailyTask(time(6), send_daily_horoscope_for_brothers, enabled=False),
    DailyTask(time(8), send_daily_message),
)
