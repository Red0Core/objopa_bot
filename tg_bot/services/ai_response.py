"""Send AI Markdown as rich content, with a legacy fallback for API limitations."""

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramNotFound
from aiogram.types import InputRichMessage, Message

from core.logger import logger
from tg_bot.services.message_context import remember_response
from tg_bot.utils.telegram_math import format_telegram_math
from tg_bot.utils.telegram_text import TelegramText, markdown_chunks, split_text

RICH_MAX_CHARS = 32768


def _rich_fits(text: str) -> bool:
    # Conservative preflight; Telegram remains authoritative for parsed blocks and nesting.
    lines = text.splitlines()
    return (
        len(text) <= RICH_MAX_CHARS
        and len(lines) <= 500
        and all(len(line) - len(line.lstrip(" >")) <= 16 for line in lines)
        and all(line.count("|") <= 21 for line in lines if line.lstrip().startswith("|"))
    )


async def _remove_placeholder(placeholder: Message | None) -> None:
    if placeholder is not None:
        try:
            await placeholder.delete()
        except TelegramAPIError:
            logger.debug("AI placeholder could not be deleted")


async def send_ai_response(message: Message, placeholder: Message | None, response_text: str) -> None:
    """Only definitive API rejections trigger retries, never ambiguous network failures."""
    if not response_text.strip():
        response_text = "Модель вернула пустой ответ."
    rich_markdown = format_telegram_math(response_text, rich=True)
    if _rich_fits(rich_markdown):
        rich = InputRichMessage(markdown=rich_markdown)
        try:
            if placeholder is not None:
                try:
                    await placeholder.edit_text(rich_message=rich)
                    await remember_response(placeholder, response_text)
                    return
                except TelegramBadRequest as exc:
                    reason = exc.message.lower()
                    if "message is not modified" in reason:
                        return
                    if "message to edit not found" not in reason and "message can't be edited" not in reason:
                        raise
            sent = await message.answer_rich(rich, reply_parameters=message.as_reply_parameters())
            await remember_response(sent, response_text)
        except TelegramBadRequest, TelegramNotFound, NotImplementedError:
            logger.info("Rich AI response rejected; using text entities")
        else:
            await _remove_placeholder(placeholder)
            return

    # Standard Telegram messages use plain text and entities, including when a rich answer is too large.
    legacy_markdown = format_telegram_math(response_text, rich=False)
    chunks = markdown_chunks(legacy_markdown, latex_escape=False)
    await _send_legacy(message, placeholder, response_text, chunks=chunks or None)


async def _send_legacy(
    message: Message,
    placeholder: Message | None,
    original: str,
    *,
    chunks: list[TelegramText] | None = None,
) -> None:
    formatted = chunks is not None
    if chunks is None:
        chunks = split_text(TelegramText(original), first_limit=2000, rest_limit=2000)
    previous = message
    for index, chunk in enumerate(chunks):
        try:
            if index == 0 and placeholder is not None:
                try:
                    await placeholder.edit_text(**chunk.message_args())
                    previous = placeholder
                    await remember_response(placeholder, chunk.text)
                    continue
                except TelegramBadRequest as exc:
                    reason = exc.message.lower()
                    if "message is not modified" in reason:
                        previous = placeholder
                        await remember_response(placeholder, chunk.text)
                        continue
                    if "message to edit not found" not in reason and "message can't be edited" not in reason:
                        raise
            previous = await previous.reply(**chunk.message_args())
        except TelegramBadRequest as exc:
            reason = exc.message.lower()
            if formatted and ("parse" in reason or "entity" in reason or "too long" in reason):
                if index == 0:
                    # Nothing has been delivered: preserve the original Markdown literally.
                    await _send_legacy(message, placeholder, original)
                    return
                for part in split_text(TelegramText(chunk.text), first_limit=2000, rest_limit=2000):
                    previous = await previous.reply(**part.message_args())
                    await remember_response(previous, part.text)
                continue
            else:
                raise
        await remember_response(previous, chunk.text)
        if index == 0:
            await _remove_placeholder(placeholder)
