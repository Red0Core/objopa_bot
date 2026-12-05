from unittest.mock import AsyncMock

import pytest
from telegramify_markdown import MessageEntity, utf16_len

from tg_bot.utils.media_sender import media_sender
from tg_bot.utils.telegram_text import (
    CAPTION_LIMIT,
    MESSAGE_LIMIT,
    TelegramText,
    edit_markdown,
    markdown_chunks,
    split_text,
)


def test_caption_and_continuation_use_separate_utf16_limits():
    text = "😀" * 2800
    content = TelegramText(text, [MessageEntity(type="bold", offset=0, length=utf16_len(text))])

    caption, first, second = split_text(content, first_limit=CAPTION_LIMIT)

    assert "".join(part.text for part in (caption, first, second)) == text
    assert [utf16_len(part.text) for part in (caption, first, second)] == [1024, 4096, 480]
    for part in (caption, first, second):
        assert [(entity.type, entity.offset, entity.length) for entity in part.entities] == [
            ("bold", 0, utf16_len(part.text))
        ]


def test_markdown_chunks_preserve_literal_punctuation_and_entity_offsets():
    (chunk,) = markdown_chunks("😀 **важно** и [ссылка](https://example.com).")
    payload = chunk.message_args()

    assert payload["text"] == "😀 важно и ссылка."
    assert payload["parse_mode"] is None
    bold, link = payload["entities"]
    assert (bold.type, bold.offset, bold.length) == ("bold", 3, 5)
    assert (link.type, link.offset, link.url) == ("text_link", 11, "https://example.com")


@pytest.mark.asyncio
async def test_long_status_edits_first_chunk_and_replies_with_the_rest():
    message = AsyncMock()
    text = "😀" * 2500

    await edit_markdown(message, f"**{text}**")

    message.edit_text.assert_awaited_once()
    message.reply.assert_awaited_once()
    first, rest = message.edit_text.await_args.kwargs, message.reply.await_args.kwargs
    assert first["text"] + rest["text"] == text
    assert first["entities"][0].length == MESSAGE_LIMIT
    assert rest["entities"][0].length == 904


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("files", "method"),
    [
        (["photo.jpg"], "reply_photo"),
        (["one.jpg", "two.jpg"], "reply_media_group"),
        (["clip.mp4"], "reply_video"),
        (["sample.pdf"], "reply_document"),
    ],
)
async def test_media_and_continuation_send_entities(tmp_path, files, method):
    paths = [tmp_path / name for name in files]
    for path in paths:
        path.write_bytes(b"sample")
    text = "😀" * 600 + " Дальше"
    content = TelegramText(text, [MessageEntity(type="italic", offset=0, length=utf16_len(text))])
    message = AsyncMock()

    assert await media_sender.send(message, paths, content)

    media_options = getattr(message, method).await_args.kwargs
    if method == "reply_media_group":
        first, second = media_options["media"]
        assert second.caption is None
        caption, caption_entities, parse_mode = first.caption, first.caption_entities, first.parse_mode
    else:
        caption, caption_entities, parse_mode = (
            media_options["caption"],
            media_options["caption_entities"],
            media_options["parse_mode"],
        )
    assert utf16_len(caption) == CAPTION_LIMIT
    assert [(entity.type, entity.offset, entity.length) for entity in caption_entities] == [("italic", 0, 1024)]
    assert parse_mode is None
    message.reply.assert_awaited_once()
    continuation = message.reply.await_args.kwargs
    assert caption + continuation["text"] == text
    assert continuation["entities"][0].length == utf16_len(continuation["text"])
    assert continuation["parse_mode"] is None
    assert all(not path.exists() for path in paths)


@pytest.mark.asyncio
async def test_external_caption_is_verbatim(tmp_path):
    path = tmp_path / "post.jpg"
    path.write_bytes(b"sample")
    caption = "😀 Скидка $20. Буквально *слово*, _имя_ и [ссылка](https://example.com)."
    message = AsyncMock()

    assert await media_sender.send(message, [path], caption)

    message.reply_photo.assert_awaited_once()
    assert message.reply_photo.await_args.kwargs == {
        "caption": caption,
        "caption_entities": None,
        "parse_mode": None,
    }


@pytest.mark.asyncio
async def test_text_only_download_uses_regular_message_limit():
    message = AsyncMock()
    body = "😀" * 700
    caption = TelegramText(
        body + " author",
        [MessageEntity(type="text_link", offset=utf16_len(body) + 1, length=6, url="https://x.com/author")],
    )

    assert CAPTION_LIMIT < utf16_len(caption.text) <= MESSAGE_LIMIT
    assert await media_sender.send(message, [], caption)

    message.reply.assert_awaited_once()
    sent = message.reply.await_args.kwargs
    assert sent["text"] == caption.text
    assert sent["entities"][0].url == "https://x.com/author"
