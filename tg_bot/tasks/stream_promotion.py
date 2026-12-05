import asyncio
import json
from html import escape

from core.config import OBZHORA_CHAT_ID
from core.logger import logger
from core.redis_client import get_redis

STREAM_PROMOTION_URL = "https://stream-promotion.ru/youtube/podpischiki-yt-kat/"

STREAM_PROMOTION_REDIS_KEY = "stream_promotion:youtube:recommended_prices"

CHECK_INTERVAL = 3600  # 1 час


async def get_stream_promotion_prices() -> dict[str, dict]:
    """
    Получает все товары из категории YouTube-подписчиков,
    которые сейчас помечены классом sp-recommended.

    Возвращает:

    {
        "33307": {
            "name": "YT Подписчики [...]",
            "price": 4232,
            "url": "https://..."
        },
        ...
    }
    """

    # Browser/TLS engine and lxml are needed only for the promotion scrape.
    import httpcloak
    from lxml import html

    session = httpcloak.Session(
        preset="chrome-latest",
        timeout=30,
        retry=3,
    )

    try:
        response = await session.get_async(STREAM_PROMOTION_URL)

        if response.status_code != 200:
            raise RuntimeError(f"Stream Promotion returned HTTP {response.status_code}")

        tree = html.fromstring(response.text)

        # Ищем div, у которого CSS-класс именно sp-recommended.
        cards = tree.xpath('//div[contains(concat(" ", normalize-space(@class), " "), " sp-recommended ")]')

        if not cards:
            raise RuntimeError("Stream Promotion: не найдено ни одного рекомендуемого тарифа")

        result = {}

        for card in cards:
            # Название
            name = card.xpath("normalize-space(.//h4/a)")

            # Ссылка
            url = card.xpath("string(.//h4/a/@href)").strip()

            # ID - 33307
            id_text = card.xpath(
                'normalize-space(.//span[contains(concat(" ", normalize-space(@class), " "), " sp-id ")])'
            )

            # 1000 = 4232р.
            price_text = card.xpath(
                'normalize-space(.//span[contains(concat(" ", normalize-space(@class), " "), " sp-price-per1000 ")])'
            )

            if not id_text or not price_text:
                logger.warning(
                    f"Stream Promotion: incomplete card: name={name} id={id_text} price={price_text}",
                )
                continue

            # "ID - 33307" -> "33307"
            _, separator, product_id = id_text.partition("-")

            if not separator:
                logger.warning(
                    f"Stream Promotion: invalid product id: {id_text}",
                )
                continue

            product_id = product_id.strip()

            # "1000 = 4232р." -> 4232
            _, separator, price_value = price_text.partition("=")

            if not separator:
                logger.warning(
                    f"Stream Promotion: invalid price: {price_text}",
                )
                continue

            price_value = (
                price_value.strip().removesuffix("р.").removesuffix("р").strip().replace(" ", "").replace("\xa0", "")
            )

            try:
                price = int(price_value)
            except ValueError:
                logger.warning(
                    f"Stream Promotion: invalid numeric price: {price_text}",
                )
                continue

            result[product_id] = {
                "name": name,
                "price": price,
                "url": url,
            }

        if not result:
            raise RuntimeError("Stream Promotion: рекомендуемые тарифы найдены, но данные из них распарсить не удалось")

        return result

    finally:
        session.close()


async def check_stream_promotion_prices(bot):
    """
    Каждый час проверяет цены рекомендуемых YouTube-подписчиков
    на Stream Promotion.

    Первый запуск:
        сохраняет текущее состояние в Redis,
        сообщение НЕ отправляет.

    Следующие проверки:
        - изменение цены;
        - новый рекомендуемый товар;
        - товар больше не рекомендуется.

    При изменениях отправляет сообщение в OBZHORA_CHAT_ID.
    """

    while True:
        try:
            current = await get_stream_promotion_prices()

            redis = await get_redis()

            raw_previous = await redis.get(STREAM_PROMOTION_REDIS_KEY)

            if isinstance(raw_previous, bytes):
                raw_previous = raw_previous.decode("utf-8")

            # -------------------------------------------------
            # Первый запуск
            # -------------------------------------------------

            if raw_previous is None:
                await redis.set(
                    STREAM_PROMOTION_REDIS_KEY,
                    json.dumps(
                        current,
                        ensure_ascii=False,
                    ),
                )

                logger.info(
                    f"Stream Promotion baseline saved: {current}",
                )

            # -------------------------------------------------
            # Уже есть предыдущие данные
            # -------------------------------------------------

            else:
                previous = json.loads(raw_previous)

                changes = []

                # ---------------------------------------------
                # Новые тарифы + изменение цены
                # ---------------------------------------------

                for product_id, product in current.items():
                    old_product = previous.get(product_id)

                    # Новый рекомендуемый товар
                    if old_product is None:
                        changes.append(
                            "🆕 <b>Новый рекомендуемый тариф</b>\n\n"
                            f"{escape(product['name'])}\n"
                            f"ID: <code>{product_id}</code>\n"
                            f"Цена: "
                            f"<b>{product['price']} ₽ / 1000</b>"
                        )

                        continue

                    old_price = int(old_product["price"])
                    new_price = int(product["price"])

                    # Цена не поменялась
                    if old_price == new_price:
                        continue

                    diff = new_price - old_price

                    if diff > 0:
                        diff_text = f"📈 +{diff} ₽"
                    else:
                        diff_text = f"📉 {diff} ₽"

                    changes.append(
                        "💰 <b>Изменилась цена</b>\n\n"
                        f"{escape(product['name'])}\n"
                        f"ID: <code>{product_id}</code>\n\n"
                        f"Было: <s>{old_price} ₽</s>\n"
                        f"Стало: <b>{new_price} ₽</b>\n"
                        f"{diff_text}"
                    )

                # ---------------------------------------------
                # Товары, которые убрали из рекомендуемых
                # ---------------------------------------------

                for product_id, product in previous.items():
                    if product_id in current:
                        continue

                    changes.append(
                        "❌ <b>Убран из рекомендуемых</b>\n\n"
                        f"{escape(product['name'])}\n"
                        f"ID: <code>{product_id}</code>\n"
                        f"Последняя цена: "
                        f"<b>{product['price']} ₽ / 1000</b>"
                    )

                # ---------------------------------------------
                # Отправляем уведомление
                # ---------------------------------------------

                if changes:
                    message = (
                        "🔔 <b>Stream Promotion</b>\n"
                        "YouTube подписчики\n\n" + "\n\n────────────\n\n".join(changes) + "\n\n"
                        f'<a href="{STREAM_PROMOTION_URL}">'
                        "Открыть страницу"
                        "</a>"
                    )

                    await bot.send_message(
                        OBZHORA_CHAT_ID,
                        message,
                        parse_mode="HTML",
                        disable_web_page_preview=True,
                    )

                    logger.info(f"Stream Promotion prices changed: {previous} -> {current}")

                else:
                    logger.info("Stream Promotion: no changes")

                # ---------------------------------------------
                # Обновляем Redis только после всей обработки
                # ---------------------------------------------

                await redis.set(
                    STREAM_PROMOTION_REDIS_KEY,
                    json.dumps(
                        current,
                        ensure_ascii=False,
                    ),
                )

        except Exception:
            logger.exception("Error in check_stream_promotion_prices")

        # Каждый час, независимо от успеха предыдущей проверки
        await asyncio.sleep(CHECK_INTERVAL)
