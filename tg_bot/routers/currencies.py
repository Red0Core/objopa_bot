import ast
import asyncio
import operator
import re
import traceback
from collections.abc import Callable
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, DecimalException, DivisionByZero, localcontext
from typing import Any

import httpx
from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message

from core.config import BACKEND_ROUTE
from core.logger import logger

router = Router()


async def build_cbr_message(requested_codes: list[str] | None = None) -> str:
    """
    Формирует сообщение с курсами ЦБ РФ и ключевой ставкой.

    Args:
        requested_codes: Список кодов валют для отображения. Если None, использует дефолтные.

    Returns:
        HTML-форматированное сообщение с курсами
    """
    if requested_codes is None:
        requested_codes = ["USD", "EUR", "BYN", "CNY"]

    async with httpx.AsyncClient() as session:
        # Получаем последнюю дату
        last_date_response = await session.get(f"{BACKEND_ROUTE}/markets/cbr/last-date")
        last_date_response.raise_for_status()
        last_date_str = last_date_response.json()["date"]

        last_date = date.fromisoformat(last_date_str)
        yesterday = last_date - timedelta(days=1)

        # Получаем курсы за последнюю дату и за вчера
        today_response = await session.get(f"{BACKEND_ROUTE}/markets/cbr/rates?date={last_date.isoformat()}")
        yesterday_response = await session.get(f"{BACKEND_ROUTE}/markets/cbr/rates?date={yesterday.isoformat()}")

        # Получаем ключевую ставку
        key_rate_response = await session.get(f"{BACKEND_ROUTE}/markets/cbr/key-rate")

        today_response.raise_for_status()
        yesterday_response.raise_for_status()
        key_rate_response.raise_for_status()

        today_data = today_response.json()
        yesterday_data = yesterday_response.json()
        key_rate_data = key_rate_response.json()

        if not today_data.get("rates"):
            return "Нет данных для отображения"

        # Создаем словари для быстрого поиска
        today_rates = {item["char_code"]: item for item in today_data["rates"]}
        yesterday_rates = {item["char_code"]: item for item in yesterday_data.get("rates", [])}

        # Формируем сообщение
        output = f"💱 <b>Курсы ЦБ РФ на {last_date.strftime('%d.%m.%Y')}</b>\n\n"

        # Ключевая ставка
        if key_rate_data.get("key_rate") is not None:
            key_rate = key_rate_data["key_rate"]
            output += f"🏦 <b>Ключевая ставка:</b> <code>{key_rate:.2f}%</code>\n\n"

        found_currencies = []
        not_found = []

        for code in requested_codes:
            if code in today_rates:
                today_item = today_rates[code]
                today_rate = today_item["rate"]

                # Рассчитываем изменение
                change_str = ""
                if code in yesterday_rates:
                    yesterday_rate = yesterday_rates[code]["rate"]
                    diff = today_rate - yesterday_rate
                    if diff > 0:
                        change_str = f" (<code>+{diff:.4f}</code>)"
                    elif diff < 0:
                        change_str = f" (<code>{diff:.4f}</code>)"
                    else:
                        change_str = " (—)"

                output += f"<b>{code}</b>: <code>{today_rate:.4f}</code> ₽{change_str}\n"
                output += f"    <i>{today_item['name']}</i>\n"
                found_currencies.append(code)
            else:
                not_found.append(code)

        # Если есть ненайденные валюты
        if not_found:
            output += f"\n⚠️ Не найдено в ЦБ: {', '.join(not_found)}"

        return output


@router.message(Command("cbr"))
async def get_cbr_rates_handler(message: Message):
    """
    Отправляет курсы ЦБ РФ за сегодня с изменениями от вчера.
    По умолчанию: USD, EUR, BYN, CNY + ключевая ставка
    Можно указать дополнительные валюты: /cbr GBP JPY
    """
    logger.info(f"Отправляем курсы валют пользователю {message.from_user.id if message.from_user else 'неизвестный'}")

    # Дефолтные валюты
    default_codes = ["USD", "EUR", "BYN", "CNY"]

    # Парсим дополнительные валюты из команды
    additional_codes = []
    if message.text:
        parts = message.text.split()[1:]  # Skip /cbr
        additional_codes = [code.upper() for code in parts]

    # Объединяем дефолтные и дополнительные (без дубликатов)
    requested_codes = list(dict.fromkeys(default_codes + additional_codes))

    try:
        output = await build_cbr_message(requested_codes)
        await message.reply(output, parse_mode="html")
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 400:
            await message.reply("Ошибка: неверный запрос")
        else:
            await message.reply("Ошибка: не удалось получить данные")
    except Exception:
        logger.error(f"Ошибка при получении курсов ЦБ: {traceback.format_exc()}")
        await message.reply("Произошла ошибка при получении данных")


_RATE_OPERATORS: dict[type[ast.operator], Callable[[Decimal, Decimal], Decimal]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
}


def _parse_rate_amount(expression: str) -> Decimal:
    expression = expression.replace(",", ".")
    if len(expression) > 128 or not re.fullmatch(r"[0-9eE.+*/() -]+", expression):
        raise ValueError("Invalid amount expression")

    def calculate(node: ast.expr) -> Decimal:
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            literal = ast.get_source_segment(expression, node)
            if literal is not None:
                return +Decimal(literal)
        if isinstance(node, ast.BinOp) and (operation := _RATE_OPERATORS.get(type(node.op))) is not None:
            left, right = calculate(node.left), calculate(node.right)
            if isinstance(node.op, ast.Div) and not right:
                raise DivisionByZero
            return operation(left, right)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            operand = calculate(node.operand)
            return -operand if isinstance(node.op, ast.USub) else operand
        raise ValueError("Unsupported amount expression")

    with localcontext(prec=50, Emax=308):
        return calculate(ast.parse(expression, mode="eval").body)


def _format_rate_amount(amount: Decimal) -> str:
    with localcontext(rounding=ROUND_HALF_UP):
        rounded = f"{amount:.3f}".rstrip("0").rstrip(".")
    return "0" if rounded == "-0" else rounded


def _parse_rate_request(arguments: str) -> tuple[list[tuple[Decimal, str]], list[str]]:
    """Каждый код завершает сумму. Коды без суммы в конце задают валюты результата."""
    terms: list[tuple[Decimal, str]] = []
    targets: list[str] = []
    start = 0
    for match in re.finditer(r"(?<![A-Za-z])[A-Za-z]{3}(?![A-Za-z])", arguments):
        expression = arguments[start : match.start()].strip()
        start = match.end()
        code = match.group().upper()
        if not expression and terms:
            targets.append(code)
            continue
        if targets or not expression or (terms and expression[0] not in "+-"):
            raise ValueError("Invalid currency expression")
        if terms:
            amount = _parse_rate_amount(expression[1:].strip())
            if expression[0] == "-":
                amount = amount.copy_negate()
        else:
            amount = _parse_rate_amount(expression)
        terms.append((amount, code))

    if not terms or arguments[start:].strip():
        raise ValueError("Missing amount or currency")
    defaults = ["USD", "RUB"] if len(terms) > 1 else ["RUB"]
    return terms, list(dict.fromkeys(targets)) or defaults


@router.message(Command("rate"))
async def convert_currency_handler(message: Message):
    """
    Конвертер валют через курсы ЦБ РФ.

    Примеры:
    /rate 5 USD
    /rate 100/3 USD RUB
    /rate 5 BYN USD RUB EUR
    /rate 100 USD + 100 RUB EUR

    Без валют назначения показывает RUB для одной суммы, USD и RUB для нескольких.
    """
    arguments = " ".join((message.text or "").split()[1:])
    try:
        terms, to_currencies = _parse_rate_request(arguments)
    except DivisionByZero:
        await message.reply("❌ На ноль делить нельзя.")
        return
    except DecimalException, SyntaxError, ValueError:
        await message.reply(
            "❌ Укажи число или выражение и код валюты.\n"
            "/rate (100 + 50)/3 USD RUB\n"
            "/rate 100 USD + 100 RUB EUR\n"
            "Без валюты назначения одна сумма выводится в RUB, несколько — в USD и RUB."
        )
        return

    currencies = dict.fromkeys([code for _, code in terms] + to_currencies)

    try:
        async with httpx.AsyncClient() as session:
            response = await session.get(f"{BACKEND_ROUTE}/markets/cbr/rates")
            response.raise_for_status()
            data = response.json()

            if not data.get("rates"):
                await message.reply("Нет данных для конвертации")
                return

            rates = {item["char_code"]: Decimal(str(item["rate"])) for item in data["rates"]}
            rates["RUB"] = Decimal(1)
            not_found_currencies = [code for code in currencies if code not in rates]

            if not_found_currencies:
                await message.reply(f"❌ Валюты не найдены в ЦБ РФ: {', '.join(not_found_currencies)}")
                return

            with localcontext(prec=50):
                amount_in_rub = sum((amount * rates[code] for amount, code in terms), Decimal(0))

            parts: list[str] = []
            for amount, code in terms:
                sign = (" − " if amount < 0 else " + ") if parts else ""
                value = amount.copy_abs() if parts else amount
                parts.append(f"{sign}<code>{_format_rate_amount(value)}</code> <b>{code}</b>")
            output = "💱 <b>Конвертация валют</b>\n\n"
            output += "".join(parts) + ":\n"

            results: list[str] = []

            for to_currency in to_currencies:
                result = amount_in_rub / rates[to_currency]
                formatted_result = _format_rate_amount(result)
                output += f"→ <code>{formatted_result}</code> <b>{to_currency}</b>\n"
                results.append(f"{formatted_result} {to_currency}")

            output += "\n"

            for code in currencies:
                if code != "RUB":
                    output += f"Курс {code} ЦБ РФ: {rates[code]:.4f} ₽\n"

            await message.reply(output, parse_mode="html")

            logger.info(f"Конвертация: {arguments} → {', '.join(results)}")

    except httpx.HTTPStatusError as e:
        if e.response.status_code == 400:
            await message.reply("Ошибка: неверный запрос")
        else:
            await message.reply("Ошибка: не удалось получить данные")
    except Exception:
        logger.error(f"Ошибка при конвертации валют: {traceback.format_exc()}")
        await message.reply("Произошла ошибка при конвертации")


@router.message(Command("rub"))
async def get_forex_rub_rates_handler(message: Message):
    """
    Отправляет курсы USD и EUR с данными из Forex (изменения за 1/7/30 дней) + EUR из ЦБ РФ.
    """
    output = "💹 <b>Курсы валют к рублю</b>\n\n"

    try:
        async with httpx.AsyncClient() as session:

            async def fetch_currency_data(from_symbol: str, to_symbol: str) -> dict[str, Any]:
                response = await session.get(f"{BACKEND_ROUTE}/markets/forex/{from_symbol}/{to_symbol}")
                response.raise_for_status()
                return response.json()

            # Получаем USD/RUB и EUR/RUB из Forex + EUR из ЦБ
            forex_results = await asyncio.gather(fetch_currency_data("USD", "RUB"), fetch_currency_data("EUR", "RUB"))

            # Получаем EUR из ЦБ РФ
            cbr_response = await session.get(f"{BACKEND_ROUTE}/markets/cbr/rates")
            cbr_response.raise_for_status()
            cbr_data = cbr_response.json()

            # Forex данные
            for data in forex_results:
                symbol = data["base"]
                market = data["quote"]
                today = data["rate"]
                change_1d = (
                    data["changes"]["day1"]["absolute"],
                    data["changes"]["day1"]["percent"],
                )
                change_7d = (
                    (data["changes"]["day7"]["absolute"], data["changes"]["day7"]["percent"])
                    if data["changes"]["day7"]
                    else None
                )
                change_30d = (
                    (data["changes"]["day30"]["absolute"], data["changes"]["day30"]["percent"])
                    if data["changes"]["day30"]
                    else None
                )

                # Формируем сообщение
                output += (
                    f"<b>{symbol}/{market} (Forex):</b>\n"
                    f"Текущая цена: <code>{today:.2f} {market}</code>\n"
                    f"🔸 За 1 день: <code>{change_1d[0]:+.2f} ({change_1d[1]:+.2f}%)</code>\n"
                )
                if change_7d:
                    output += f"🔹 За 7 дней: <code>{change_7d[0]:+.2f} ({change_7d[1]:+.2f}%)</code>\n"
                if change_30d:
                    output += f"🔸 За 30 дней: <code>{change_30d[0]:+.2f} ({change_30d[1]:+.2f}%)</code>\n"

                output += "\n"

            # ЦБ РФ данные для EUR
            if cbr_data.get("rates"):
                cbr_rates = {item["char_code"]: item for item in cbr_data["rates"]}
                if "EUR" in cbr_rates:
                    eur_cbr = cbr_rates["EUR"]
                    output += (
                        f"<b>EUR/RUB (ЦБ РФ):</b>\n"
                        f"Курс: <code>{eur_cbr['rate']:.4f} RUB</code>\n"
                        f"    <i>{eur_cbr['name']}</i>\n"
                    )
                if "USD" in cbr_rates:
                    usd_cbr = cbr_rates["USD"]
                    output += (
                        f"\n<b>USD/RUB (ЦБ РФ):</b>\n"
                        f"Курс: <code>{usd_cbr['rate']:.4f} RUB</code>\n"
                        f"    <i>{usd_cbr['name']}</i>\n"
                    )

    except httpx.HTTPStatusError:
        output += "\n❌ Ошибка: не удалось получить данные"
        await message.reply(output, parse_mode="html")
        return
    except Exception as e:
        logger.error(f"Ошибка: {traceback.format_exc()}")
        await message.reply(f"❌ Ошибка: {e}")
        return

    await message.reply(output, parse_mode="html")
    logger.info(f"Успешно отправил курсы USD/EUR для {message.from_user.id if message.from_user else 'unknown'}")
