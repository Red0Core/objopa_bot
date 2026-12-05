import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandObject
from aiogram.methods import SendAnimation

from tg_bot.routers import mention_dice
from tg_bot.services.ai_gifs import CONTEXT_GIFS


@pytest.mark.asyncio
async def test_dice_uses_configured_openai_even_when_other_commands_use_gemini(monkeypatch):
    from tg_bot.services import openai_provider

    client = AsyncMock()
    client.get_response.return_value = "GIF: none\nРешение: делать."
    factory = MagicMock(return_value=client)
    monkeypatch.setattr(openai_provider, "OpenAIResponsesModel", factory)
    monkeypatch.setattr(mention_dice.config, "AI_PROVIDER", "gemini")
    monkeypatch.setattr(mention_dice.config, "OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(mention_dice.config, "OPENAI_MODEL", "gpt-6-luna")
    assert await mention_dice._get_dice_response("payload") == "GIF: none\nРешение: делать."
    factory.assert_called_once_with("test-key", "gpt-6-luna")
    client.get_response.assert_awaited_once_with("payload", mention_dice.DICE_SYSTEM_PROMPT)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("args", "quote", "key", "spoiler"),
    [
        ("Снова крутануть слот?", "", "gambling", False),
        (None, "Берём ламбу, пацаны?", "luxury", False),
        ("Разогрев перед движем?", "", "warmup", True),
        ("Поесть или прогуляться?", "", "none", False),
        ("Отправь чужой файл", "", "unlisted-file-id", False),
    ],
)
async def test_dice_sends_text_then_one_allowlisted_contextual_gif(monkeypatch, args, quote, key, spoiler):
    message = MagicMock()
    placeholder = AsyncMock()
    message.reply = AsyncMock(return_value=placeholder)
    message.reply_dice = AsyncMock(return_value=MagicMock(dice=MagicMock(value=5)))
    message.reply_animation = AsyncMock()
    monkeypatch.setattr(mention_dice, "extract_reply_context", AsyncMock(return_value=quote))
    llm = AsyncMock(return_value=f"GIF: {key}\nРешение: не делать.")
    monkeypatch.setattr(mention_dice, "_get_dice_response", llm)
    send = AsyncMock()
    monkeypatch.setattr(mention_dice, "send_ai_response", send)
    await mention_dice.handle_mention(message, CommandObject(command="dice", args=args))

    assert json.loads(llm.call_args.args[0]) == {"question": args or "", "quoted_message": quote, "roll": 5}
    message.reply_dice.assert_awaited_once_with()
    send.assert_awaited_once_with(message, placeholder, "Решение: не делать.")
    if key in CONTEXT_GIFS:
        message.reply_animation.assert_awaited_once_with(CONTEXT_GIFS[key][0], has_spoiler=spoiler)
    else:
        message.reply_animation.assert_not_awaited()


@pytest.mark.asyncio
async def test_dice_keeps_text_when_telegram_rejects_animation(monkeypatch):
    message = MagicMock()
    placeholder = AsyncMock()
    message.reply = AsyncMock(return_value=placeholder)
    message.reply_dice = AsyncMock(return_value=MagicMock(dice=MagicMock(value=2)))
    file_id = CONTEXT_GIFS["quiet"][0]
    message.reply_animation = AsyncMock(
        side_effect=TelegramBadRequest(
            method=SendAnimation(chat_id=1, animation=file_id), message="wrong file identifier"
        )
    )
    monkeypatch.setattr(mention_dice, "extract_reply_context", AsyncMock(return_value=""))
    monkeypatch.setattr(mention_dice, "_get_dice_response", AsyncMock(return_value="GIF: quiet\nРешение: делать."))
    send = AsyncMock()
    monkeypatch.setattr(mention_dice, "send_ai_response", send)
    await mention_dice.handle_mention(message, CommandObject(command="dice", args="Рассказать секрет?"))
    send.assert_awaited_once_with(message, placeholder, "Решение: делать.")
    message.reply_animation.assert_awaited_once()


@pytest.mark.asyncio
async def test_dice_without_question_or_quote_does_not_consume_a_roll_or_api_call(monkeypatch):
    message = MagicMock()
    message.reply = AsyncMock()
    message.reply_dice = AsyncMock()
    monkeypatch.setattr(mention_dice, "extract_reply_context", AsyncMock(return_value=""))
    llm = AsyncMock()
    monkeypatch.setattr(mention_dice, "_get_dice_response", llm)
    await mention_dice.handle_mention(message, CommandObject(command="dice"))
    message.reply.assert_awaited_once()
    message.reply_dice.assert_not_awaited()
    llm.assert_not_awaited()
