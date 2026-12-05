from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import EditMessageText

from tg_bot.services import ai_response
from tg_bot.utils.telegram_text import TelegramText


def bad(reason):
    return TelegramBadRequest(method=EditMessageText(chat_id=1, message_id=1, text="test"), message=reason)


def messages():
    message = MagicMock()
    placeholder = MagicMock()
    message.answer_rich = AsyncMock(return_value=message)
    message.reply = AsyncMock(return_value=message)
    placeholder.edit_text = AsyncMock(return_value=placeholder)
    placeholder.reply = AsyncMock(return_value=placeholder)
    placeholder.delete = AsyncMock()
    return message, placeholder


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "Привет!",
        "# Статья\n\n## Раздел\nТекст **статьи**.",
        "| Компонент | Статус |\n|---|---|\n| Backend | ✅ Готов |",
        "```python\nprint('ok')\n```",
        "abc " * 2000,
    ],
)
async def test_raw_markdown_is_edited_as_one_rich_message_without_legacy_conversion(monkeypatch, text):
    message, placeholder = messages()
    monkeypatch.setattr(ai_response, "markdown_chunks", lambda text: pytest.fail("Rich must stay raw"))
    await ai_response.send_ai_response(message, placeholder, text)
    placeholder.edit_text.assert_awaited_once()
    assert placeholder.edit_text.call_args.kwargs["rich_message"].markdown == text
    assert "parse_mode" not in placeholder.edit_text.call_args.kwargs
    message.answer_rich.assert_not_awaited()
    placeholder.delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_rich_format_error_uses_legacy_once(monkeypatch):
    message, placeholder = messages()
    placeholder.edit_text.side_effect = [bad("Can't parse rich message"), placeholder]
    formatter = MagicMock(return_value=[TelegramText("Legacy text")])
    monkeypatch.setattr(ai_response, "markdown_chunks", formatter)
    await ai_response.send_ai_response(message, placeholder, "**Raw text**")
    formatter.assert_called_once_with("**Raw text**", latex_escape=False)
    assert placeholder.edit_text.await_count == 2
    assert placeholder.edit_text.call_args.kwargs == {"text": "Legacy text", "entities": None, "parse_mode": None}
    message.answer_rich.assert_not_awaited()
    message.reply.assert_not_awaited()


@pytest.mark.asyncio
async def test_uneditable_placeholder_sends_rich_once_then_deletes():
    message, placeholder = messages()
    placeholder.edit_text.side_effect = bad("message can't be edited")
    await ai_response.send_ai_response(message, placeholder, "# Heading")
    message.answer_rich.assert_awaited_once()
    assert message.answer_rich.call_args.args[0].markdown == "# Heading"
    placeholder.delete.assert_awaited_once()
    message.reply.assert_not_awaited()


@pytest.mark.asyncio
async def test_unknown_api_method_falls_back():
    message, _ = messages()
    message.answer_rich.side_effect = bad("method not found")
    await ai_response.send_ai_response(message, None, "**Fallback**")
    message.answer_rich.assert_awaited_once()
    message.reply.assert_awaited_once()
    options = message.reply.call_args.kwargs
    assert options["text"] == "Fallback" and options["parse_mode"] is None
    assert options["entities"][0].type == "bold"


@pytest.mark.asyncio
async def test_network_failure_does_not_retry_or_duplicate():
    message, placeholder = messages()
    placeholder.edit_text.side_effect = TelegramNetworkError(
        method=EditMessageText(chat_id=1, message_id=1, text="test"), message="timeout"
    )
    with pytest.raises(TelegramNetworkError):
        await ai_response.send_ai_response(message, placeholder, "Text")
    message.answer_rich.assert_not_awaited()
    message.reply.assert_not_awaited()


@pytest.mark.asyncio
async def test_long_answer_falls_back_without_loss():
    message, placeholder = messages()
    text = ("abc " * 10000).rstrip()
    await ai_response.send_ai_response(message, placeholder, f"**{text}**")
    assert "rich_message" not in placeholder.edit_text.call_args.kwargs
    sent = [placeholder.edit_text.call_args.kwargs, *[call.kwargs for call in placeholder.reply.call_args_list]]
    assert "".join(part["text"] for part in sent) == text
    assert all(part["entities"][0].type == "bold" for part in sent)
    message.answer_rich.assert_not_awaited()


@pytest.mark.asyncio
async def test_legacy_parse_failure_preserves_original_text_as_plain():
    message, placeholder = messages()
    placeholder.edit_text.side_effect = [bad("rich invalid"), bad("can't parse entities"), placeholder]
    text = "**original**\n```python\nprint('x')\n```"
    await ai_response.send_ai_response(message, placeholder, text)
    assert placeholder.edit_text.call_args.kwargs["text"] == text
    assert placeholder.edit_text.call_args.kwargs["entities"] is None
    assert placeholder.edit_text.call_args.kwargs["parse_mode"] is None
    message.reply.assert_not_awaited()


@pytest.mark.parametrize("text", ["- item\n" * 501, ">" * 17 + "nested", "|" * 22])
def test_rich_preflight_falls_back_for_conservative_block_depth_and_column_limits(text):
    assert not ai_response._rich_fits(text)


@pytest.mark.asyncio
async def test_later_chunk_failure_does_not_resend_first_chunk(monkeypatch):
    message, placeholder = messages()
    monkeypatch.setattr(
        ai_response, "markdown_chunks", lambda text, **kwargs: [TelegramText("first"), TelegramText("second")]
    )
    placeholder.reply.side_effect = [bad("can't parse entities"), placeholder]
    await ai_response.send_ai_response(message, placeholder, "x" * 33000)
    placeholder.edit_text.assert_awaited_once_with(text="first", entities=None, parse_mode=None)
    assert placeholder.reply.call_args.kwargs["text"] == "second"
    assert placeholder.reply.call_args.kwargs["parse_mode"] is None


@pytest.mark.asyncio
async def test_long_unicode_rejected_by_legacy_preserves_original():
    message, placeholder = messages()
    original = "😀" * 33000
    placeholder.edit_text.side_effect = [bad("message is too long"), placeholder]
    await ai_response.send_ai_response(message, placeholder, original)
    sent = [placeholder.edit_text.call_args.kwargs["text"]]
    sent.extend(call.kwargs["text"] for call in placeholder.reply.call_args_list)
    assert "".join(sent) == original
    assert all(len(chunk.encode("utf-16-le")) // 2 <= 4096 for chunk in sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("with_placeholder", [True, False])
async def test_native_math_is_sent_for_both_rich_paths(with_placeholder):
    message, placeholder = messages()
    text = r"**Формула** \(\frac{1}{2}\), $x^2$." + "\n\n" + r"\[\int_0^1 x\,dx\]"
    await ai_response.send_ai_response(message, placeholder if with_placeholder else None, text)
    rich = (
        placeholder.edit_text.call_args.kwargs["rich_message"]
        if with_placeholder
        else message.answer_rich.call_args.args[0]
    )
    assert rich.model_dump(exclude_none=True)["markdown"] == (
        r"**Формула** $\frac{1}{2}$, $x^2$." + "\n\n" + r"$$\int_0^1 x\,dx$$"
    )


@pytest.mark.asyncio
async def test_math_legacy_fallback_keeps_code_and_complex_latex():
    message, _ = messages()
    message.answer_rich.side_effect = bad("Can't parse rich message")
    text = r"**Ответ** \(x_2^3\), `\(\frac{1}{2}\)`. Цена $10." + "\n\n" + r"\[\int_0^1 x\,dx\]"
    await ai_response.send_ai_response(message, None, text)
    options = message.reply.call_args.kwargs
    assert r"Ответ x₂³, \(\frac{1}{2}\). Цена $10." in options["text"]
    assert r"\int_0^1 x\,dx" in options["text"]
    assert [entity.type for entity in options["entities"]] == ["bold", "code", "pre"]
    assert options["parse_mode"] is None
