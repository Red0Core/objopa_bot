from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.types import Message

from tg_bot.routers import gpt_router
from tg_bot.services.ai_gifs import ASK_GIF_PROMPT, CONTEXT_GIF_PROMPT, CONTEXT_GIFS
from tg_bot.services.gpt import GeminiChatModel, GeminiModel
from tg_bot.services.openai_provider import OpenAIResponsesChat, OpenAIResponsesModel


def incoming(text: str) -> Message:
    return Message(message_id=7, date=0, chat={"id": 1, "type": "private"}, text=text)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["openai", "gemini"])
@pytest.mark.parametrize("command", ["ask", "chat"])
@pytest.mark.parametrize(
    ("raw", "key"),
    [
        ("GIF: luxury\n**Берём ламбу.**", "luxury"),
        ("GIF: warmup\n**Берём ламбу.**", "warmup"),
        ("GIF: none\n**Берём ламбу.**", None),
        ("GIF: invented-file-id\n**Берём ламбу.**", None),
        ("GIF: quiet, luxury\n**Берём ламбу.**", None),
        ("**Берём ламбу.**", None),
    ],
)
async def test_context_gif_for_both_commands_and_providers(monkeypatch, provider, command, raw, key):
    models = {
        "openai": (OpenAIResponsesModel, OpenAIResponsesChat),
        "gemini": (GeminiModel, GeminiChatModel),
    }
    ask_type, chat_type = models[provider]
    model = MagicMock(spec=ask_type if command == "ask" else chat_type)
    outgoing = MagicMock()
    outgoing.text = AsyncMock()
    outgoing.gif = AsyncMock()
    placeholder = incoming("Работаю")
    monkeypatch.setattr(Message, "answer", AsyncMock(return_value=placeholder))
    monkeypatch.setattr(Message, "reply_animation", outgoing.gif)
    monkeypatch.setattr(gpt_router, "send_ai_response", outgoing.text)
    monkeypatch.setattr(gpt_router, "_download_attachment", AsyncMock(return_value=None))
    monkeypatch.setattr(gpt_router, "AI_PROVIDER", provider)

    if command == "ask":
        model.get_response.return_value = raw
        monkeypatch.setattr(gpt_router, "create_ai_model", lambda: model)
        original = incoming("/ask Купим ламбу?")
        await gpt_router.handle_ask_gpt(original)
        model.get_response.assert_awaited_once_with("Купим ламбу?", ASK_GIF_PROMPT)
        prompt = model.get_response.call_args.args[1]
    else:
        model.send_message.return_value = raw
        manager = MagicMock(get_chat=AsyncMock(side_effect=[None, model]), create_chat=AsyncMock())
        monkeypatch.setattr(gpt_router, "ChatSessionManager", lambda: manager)
        monkeypatch.setattr(gpt_router, "create_ai_chat", lambda: model)
        await gpt_router.start_session(incoming("/chat Пиши покороче"))
        prompt = model.new_chat.call_args.args[0]
        assert prompt.startswith(CONTEXT_GIF_PROMPT)
        assert prompt.endswith("Пиши покороче")
        original = incoming("Купим ламбу?")
        await gpt_router.handle_gpt_chat(original)
        model.send_message.assert_awaited_once()

    assert len(CONTEXT_GIFS) == 11
    for gif_key, (file_id, description) in CONTEXT_GIFS.items():
        assert f"- {gif_key}: {description}" in prompt
        assert file_id not in prompt
    outgoing.text.assert_awaited_once_with(original, placeholder, "**Берём ламбу.**")
    if key is None:
        outgoing.gif.assert_not_awaited()
    else:
        assert [call[0] for call in outgoing.mock_calls] == ["text", "gif"]
        outgoing.gif.assert_awaited_once_with(CONTEXT_GIFS[key][0], has_spoiler=key == "warmup")


@pytest.mark.asyncio
@pytest.mark.parametrize("model_type", [OpenAIResponsesModel, GeminiModel])
async def test_ask_model_can_choose_a_gif_as_the_entire_answer(monkeypatch, model_type):
    model = MagicMock(spec=model_type)
    model.get_response.return_value = "GIF: eshkere"
    monkeypatch.setattr(gpt_router, "create_ai_model", lambda: model)
    monkeypatch.setattr(gpt_router, "_download_attachment", AsyncMock(return_value=None))
    placeholder = incoming("Работаю")
    animation, delete, send = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(Message, "answer", AsyncMock(return_value=placeholder))
    monkeypatch.setattr(Message, "reply_animation", animation)
    monkeypatch.setattr(Message, "delete", delete)
    monkeypatch.setattr(gpt_router, "send_ai_response", send)

    await gpt_router.handle_ask_gpt(incoming("/ask Как тебе?"))

    model.get_response.assert_awaited_once_with("Как тебе?", ASK_GIF_PROMPT)
    animation.assert_awaited_once_with(CONTEXT_GIFS["eshkere"][0], has_spoiler=False)
    delete.assert_awaited_once()
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_pastebin_receives_clean_chat_answer(monkeypatch):
    model = MagicMock(spec=GeminiChatModel)
    model.send_message.return_value = "GIF: none\nОтвет для Pastebin."
    manager = MagicMock(get_chat=AsyncMock(return_value=model))
    monkeypatch.setattr(gpt_router, "AI_PROVIDER", "gemini")
    monkeypatch.setattr(gpt_router, "ChatSessionManager", lambda: manager)
    monkeypatch.setattr(gpt_router, "_download_attachment", AsyncMock(return_value=None))
    monkeypatch.setattr(Message, "answer", AsyncMock(return_value=incoming("Working")))
    monkeypatch.setattr(Message, "edit_text", AsyncMock())
    animation = AsyncMock()
    monkeypatch.setattr(Message, "reply_animation", animation)
    upload = AsyncMock(return_value="https://example.com/paste")
    monkeypatch.setattr(gpt_router, "upload_to_pastebin", upload)

    await gpt_router.handle_gpt_chat(incoming("Объясни формулу pastebin"))

    upload.assert_awaited_once_with("Ответ для Pastebin.")
    animation.assert_not_awaited()
