import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram import Bot
from aiogram.types import Message

from tg_bot.routers import gpt_router
from tg_bot.services.ai_gifs import ASK_GIF_PROMPT
from tg_bot.services.gpt import GeminiChatModel, GeminiFile, GeminiModel
from tg_bot.services.openai_provider import OpenAIResponsesChat, OpenAIResponsesModel


def incoming(message_id, *, chat_id=1, **fields):
    return Message(
        message_id=message_id,
        date=0,
        chat={"id": chat_id, "type": "private"},
        from_user={"id": 123, "is_bot": False, "first_name": "Test"},
        **fields,
    )


def photo(message_id, *, caption=None, chat_id=1):
    return incoming(
        message_id,
        chat_id=chat_id,
        media_group_id="shared-id",
        caption=caption,
        photo=[{"file_id": f"file-{message_id}", "file_unique_id": f"unique-{message_id}", "width": 10, "height": 10}],
    )


@pytest.fixture
def routes(monkeypatch, tmp_path):
    collector = gpt_router.media_collector
    monkeypatch.setattr(collector, "_albums", {})
    monkeypatch.setattr(collector, "quiet_period", 0.02)
    bot = Bot("987:testing")
    sent = AsyncMock()
    gif = AsyncMock()
    monkeypatch.setattr(gpt_router, "send_ai_response", sent)
    monkeypatch.setattr(Message, "reply_animation", gif)
    monkeypatch.setattr(Message, "answer", AsyncMock(return_value=incoming(99, text="Загрузка")))
    monkeypatch.setattr(Message, "reply", AsyncMock())

    async def download(_message, source):
        if not source.photo and not source.video:
            return None
        path = tmp_path / f"{source.chat.id}-{source.message_id}"
        path.write_bytes(b"fixture")
        filename = "clip.mp4" if source.video else "photo.jpg"
        return GeminiFile(path, filename=filename, telegram_id=str(source.message_id))

    downloads = AsyncMock(side_effect=download)
    monkeypatch.setattr(gpt_router, "_download_attachment", downloads)

    async def feed(message):
        return await gpt_router.router.propagate_event("message", message, bot=bot)

    return feed, sent, gif, downloads


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["openai", "gemini"])
@pytest.mark.parametrize("mode", ["ask", "chat"])
async def test_album_is_one_ordered_model_request(monkeypatch, routes, provider, mode):
    feed, sent, gif, downloads = routes
    ask_type, chat_type = {
        "openai": (OpenAIResponsesModel, OpenAIResponsesChat),
        "gemini": (GeminiModel, GeminiChatModel),
    }[provider]
    model = MagicMock(spec=ask_type if mode == "ask" else chat_type)
    model.get_response = AsyncMock(return_value="GIF: quiet\nОтвет")
    model.send_message = AsyncMock(return_value="GIF: quiet\nОтвет")
    monkeypatch.setattr(gpt_router, "AI_PROVIDER", provider)
    monkeypatch.setattr(gpt_router, "create_ai_model", lambda: model)
    monkeypatch.setattr(gpt_router, "ChatSessionManager", lambda: MagicMock(get_chat=AsyncMock(return_value=model)))
    first = photo(10, caption="Первый ракурс")
    second = incoming(
        11,
        media_group_id="shared-id",
        caption="/ask Сравни кадры" if mode == "ask" else "Сравни кадры",
        video={"file_id": "video", "file_unique_id": "video-unique", "width": 10, "height": 10, "duration": 1},
    )

    await asyncio.gather(feed(second), feed(first), feed(second))

    assert [call.args[1].message_id for call in downloads.await_args_list] == [10, 11]
    if mode == "ask":
        model.get_response.assert_awaited_once_with("Сравни кадры\nПервый ракурс", ASK_GIF_PROMPT)
        files = [call.args[0] for call in model.add_file.call_args_list]
    else:
        model.send_message.assert_awaited_once()
        assert "Первый ракурс\nСравни кадры" in model.send_message.await_args.args[0]
        files = model.send_message.await_args.kwargs["attachments"]
    assert [file.telegram_id for file in files] == ["10", "11"]
    assert all(not file.file_path.exists() for file in files)
    sent.assert_awaited_once()
    gif.assert_awaited_once()


@pytest.mark.asyncio
async def test_ask_reply_to_album_uses_cached_members_and_album_caption(monkeypatch, routes):
    feed, sent, _, downloads = routes
    model = MagicMock(spec=GeminiModel)
    model.get_response.return_value = "Ответ"
    monkeypatch.setattr(gpt_router, "AI_PROVIDER", "gemini")
    monkeypatch.setattr(gpt_router, "ChatSessionManager", lambda: MagicMock(get_chat=AsyncMock(return_value=None)))
    monkeypatch.setattr(gpt_router, "create_ai_model", lambda: model)

    original = photo(21)
    unrelated = photo(30, caption="Другой чат", chat_id=2)
    await asyncio.gather(feed(original), feed(photo(22, caption="Подпись альбома")), feed(unrelated))
    downloads.assert_not_awaited()
    await feed(incoming(23, text="/ask Что тут?", reply_to_message=original))

    assert [call.args[1].message_id for call in downloads.await_args_list] == [21, 22]
    assert "Подпись альбома" in model.get_response.await_args.args[0]
    assert "Другой чат" not in model.get_response.await_args.args[0]
    sent.assert_awaited_once()


@pytest.mark.asyncio
async def test_fast_chat_follow_up_waits_for_album_without_caption(monkeypatch, routes):
    feed, sent, gif, _ = routes
    model = MagicMock(spec=GeminiChatModel)
    model.files_to_upload = []
    model.add_files.side_effect = model.files_to_upload.extend

    async def respond(*args, **kwargs):
        assert [file.telegram_id for file in model.files_to_upload] == ["31", "32"]
        for file in model.files_to_upload:
            file.file_path.unlink()
        return "Ответ"

    model.send_message.side_effect = respond
    monkeypatch.setattr(gpt_router, "AI_PROVIDER", "gemini")
    monkeypatch.setattr(gpt_router, "ChatSessionManager", lambda: MagicMock(get_chat=AsyncMock(return_value=model)))

    await asyncio.gather(feed(photo(31)), feed(photo(32)), feed(incoming(33, text="Сравни фото")))

    model.add_files.assert_called_once()
    model.send_message.assert_awaited_once()
    Message.reply.assert_awaited_once_with("Альбом получен. Отправьте вопрос для обработки.")
    sent.assert_awaited_once()
    gif.assert_not_awaited()
