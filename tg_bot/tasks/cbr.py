import asyncio
from datetime import datetime, timedelta, timezone

import httpx

from core.config import BACKEND_ROUTE, OBZHORA_CHAT_ID
from core.logger import logger
from core.redis_client import get_redis
from tg_bot.routers.currencies import build_cbr_message


async def check_cbr_update(bot):
    """
    Проверяет обновление курсов ЦБ РФ:
    - До 17:00 МСК: каждый час
    - С 17:00 до 19:00 МСК: каждые 3 минуты
    При обновлении отправляет уведомление с курсами.
    """
    redis_key = "cbr:notified_date"
    moscow_tz = timezone(timedelta(hours=3))  # Moscow UTC+3
    check_interval = 3600

    while True:
        try:
            # Определяем текущее московское время
            moscow_now = datetime.now(moscow_tz)
            current_hour = moscow_now.hour

            # Определяем интервал проверки
            if current_hour < 17:
                # До 17:00 - каждый час
                check_interval = 3600  # 1 час
            elif current_hour < 19:
                # С 17:00 до 19:00 - каждые 3 минуты
                check_interval = 180  # 3 минуты
            else:
                # После 19:00 - каждый час до следующего дня
                check_interval = 3600

            async with httpx.AsyncClient() as session:
                # Получаем последнюю дату
                response = await session.get(f"{BACKEND_ROUTE}/markets/cbr/last-date")
                response.raise_for_status()
                current_date = response.json()["date"]

                # Проверяем Redis - отправляли ли уже уведомление для этой даты
                redis = await get_redis()
                last_notified = await redis.get(redis_key)

                if last_notified != current_date:
                    # Новая дата! Отправляем уведомление
                    logger.info(f"New CBR date detected: {current_date} (was: {last_notified})")

                    # Используем стандартную функцию для формирования сообщения
                    # Показываем только основные валюты: USD, EUR, CNY
                    message = await build_cbr_message(requested_codes=["USD", "EUR", "CNY", "BYN"])

                    # Добавляем заголовок уведомления
                    message = f"🔔 <b>Обновление курсов ЦБ РФ</b>\n\n{message}"

                    # Отправляем в чат
                    await bot.send_message(OBZHORA_CHAT_ID, message, parse_mode="html")

                    # Сохраняем дату в Redis
                    await redis.set(redis_key, current_date)
                    logger.info(f"CBR update notification sent for {current_date}")

        except Exception as e:
            logger.error(f"Error in check_cbr_update: {e}")

        # Ждём до следующей проверки
        await asyncio.sleep(check_interval)
