import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx2
import openai
import pytest
from aiogram.types import Message

from core import config
from tg_bot.services import gpt, openai_media, openai_provider
from tg_bot.services.openai_provider import OpenAIResponsesChat, OpenAIResponsesModel


@pytest.fixture
def api(monkeypatch):
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    client.audio.transcriptions.create = AsyncMock(return_value=SimpleNamespace(text="Bonjour мир"))
    output = SimpleNamespace(type="output_text", text="Answer.", annotations=[])
    client.responses.create = AsyncMock(
        return_value=SimpleNamespace(
            model="gpt-6-luna",
            status="completed",
            usage=None,
            output_text="Answer.",
            output=[SimpleNamespace(type="message", content=[output])],
        )
    )
    factory = MagicMock(return_value=client)
    monkeypatch.setattr(openai_provider.openai, "AsyncOpenAI", factory)
    monkeypatch.setattr(config, "OPENAI_WEB_SEARCH_ENABLED", True)
    return client, factory


def attachment(tmp_path, filename, mime, body=b"test source"):
    path = tmp_path / filename
    path.write_bytes(body)
    return gpt.GeminiFile(path, mime, filename)


def test_provider_choice_with_inactive_key_missing(monkeypatch):
    monkeypatch.setattr(config, "AI_PROVIDER", "openai")
    monkeypatch.setattr(config, "OPENAI_API_KEY", "fake")
    monkeypatch.setattr(config, "GEMINI_API_KEY", "")
    assert isinstance(gpt.create_ai_model(), OpenAIResponsesModel)
    assert isinstance(gpt.create_ai_chat(), OpenAIResponsesChat)
    monkeypatch.setattr(config, "AI_PROVIDER", "gemini")
    monkeypatch.setattr(config, "GEMINI_API_KEY", "fake")
    monkeypatch.setattr(config, "OPENAI_API_KEY", "")
    gpt._load_gemini_runtime()
    monkeypatch.setattr(gpt.genai, "Client", MagicMock())
    assert isinstance(gpt.create_ai_model(), gpt.GeminiModel)
    assert isinstance(gpt.create_ai_chat(), gpt.GeminiChatModel)


@pytest.mark.asyncio
async def test_responses_search_and_clickable_citations(api, monkeypatch):
    client, factory = api
    monkeypatch.setattr(
        "tg_bot.services.web_search.WebSearchService.search",
        AsyncMock(side_effect=AssertionError("Serper must not run")),
    )
    result = client.responses.create.return_value
    result.output[0].content[0].annotations = [
        SimpleNamespace(type="url_citation", start_index=0, end_index=7, url="https://example.com/doc"),
    ]
    result.output.append(SimpleNamespace(type="web_search_call", status="completed"))
    model = OpenAIResponsesModel("mock-key", "gpt-6-luna")
    assert (
        await model.get_response("Read https://example.com/doc", "Be brief") == "Answer. [1](https://example.com/doc)"
    )
    request = client.responses.create.call_args.kwargs
    assert request["tools"] == [{"type": "web_search", "search_context_size": "low"}]
    assert request["max_tool_calls"] == config.OPENAI_MAX_TOOL_CALLS
    assert request["reasoning"] == {"effort": config.OPENAI_REASONING_EFFORT}
    assert request["max_output_tokens"] == config.OPENAI_MAX_OUTPUT_TOKENS
    assert request["store"] is False
    assert "Be brief" in request["instructions"] and "Serper" not in request["instructions"]
    assert "Give useful detail for substantial questions." in request["instructions"]
    assert "preserve important sections, figures, conditions and conclusions" in request["instructions"]
    assert "respect requests for brevity" in request["instructions"]
    assert "Cite sources beside the claims they support." in request["instructions"]
    assert request["input"][0]["content"][0]["text"].endswith("https://example.com/doc")
    assert factory.call_args.kwargs["max_retries"] == 0
    with pytest.raises(gpt.AIModelError, match="публичные"):
        await model.get_response("http://127.0.0.1/")
    assert client.responses.create.await_count == 1


@pytest.mark.asyncio
async def test_output_text_fallback_removes_unannotated_native_citation(api):
    client, _ = api
    result = client.responses.create.return_value
    result.output = []
    result.output_text = "Answer. \ue200cite\ue202turn0search0\ue201"

    assert await OpenAIResponsesModel("fake", "gpt-6-luna").get_response("Question") == "Answer."


@pytest.mark.asyncio
async def test_completed_refusal_preserves_the_model_explanation(api):
    client, _ = api
    result = client.responses.create.return_value
    result.output[0].content = [SimpleNamespace(type="refusal", refusal="I can help with a safer alternative.")]
    result.output_text = ""

    assert (
        await OpenAIResponsesModel("fake", "gpt-6-luna").get_response("Question")
        == "I can help with a safer alternative."
    )


@pytest.mark.asyncio
async def test_web_can_be_disabled(api, monkeypatch):
    client, _ = api
    monkeypatch.setattr(config, "OPENAI_WEB_SEARCH_ENABLED", False)
    await OpenAIResponsesModel("fake", "gpt-6-luna").get_response("text")
    request = client.responses.create.call_args.kwargs
    assert request["tools"] == [] and request["tool_choice"] == "none"
    assert request["max_tool_calls"] is openai.omit


@pytest.mark.asyncio
async def test_other_model_omits_luna_verbosity_setting(api):
    client, _ = api
    await OpenAIResponsesModel("fake", "o3").get_response("text")
    assert client.responses.create.call_args.kwargs["text"] is openai.omit


@pytest.mark.parametrize(
    "filename,kind",
    [
        ("photo.jpg", "input_image"),
        ("photo.png", "input_image"),
        ("photo.webp", "input_image"),
        ("test.pdf", "input_file"),
        ("report.docx", "input_file"),
        ("sheet.xlsx", "input_file"),
        ("slides.pptx", "input_file"),
        ("file.csv", "input_file"),
        ("notes.md", "input_file"),
        ("data.json", "input_file"),
        ("notes.txt", "input_file"),
    ],
)
@pytest.mark.asyncio
async def test_inline_attachments_preserve_filename_and_data(api, tmp_path, filename, kind):
    client, _ = api
    file = attachment(tmp_path, filename, None)
    model = OpenAIResponsesModel("fake", "gpt-6-luna")
    model.add_file(file)
    await model.get_response("Analyse")
    parts = client.responses.create.call_args.kwargs["input"][0]["content"]
    assert filename in parts[1]["text"]
    assert parts[2]["type"] == kind
    assert (parts[2].get("image_url") or parts[2]["file_data"]).endswith("dGVzdCBzb3VyY2U=")
    if kind == "input_file":
        assert parts[2]["filename"] == filename
    else:
        assert parts[2]["detail"] == "high"
    assert not file.file_path.exists()


@pytest.mark.parametrize(
    "filename,mime",
    [
        ("voice.ogg", "audio/ogg"),
        ("speech.flac", "audio/flac"),
        ("sound.mp3", "audio/mpeg"),
        ("sound.wav", "audio/wav"),
        ("sound.m4a", "audio/mp4"),
    ],
)
@pytest.mark.asyncio
async def test_audio_transcript_only_skips_luna(api, tmp_path, monkeypatch, filename, mime):
    client, _ = api
    monkeypatch.setattr(openai_media, "probe", AsyncMock(return_value=openai_media.MediaInfo(7, True)))
    model = OpenAIResponsesModel("fake", "gpt-6-luna")
    file = attachment(tmp_path, filename, mime)
    model.add_file(file)
    assert "Bonjour мир" in await model.get_response("просто расшифруй аудио")
    client.responses.create.assert_not_awaited()
    client.audio.transcriptions.create.assert_awaited_once()
    params = client.audio.transcriptions.create.call_args.kwargs
    assert params["model"] == config.OPENAI_TRANSCRIPTION_MODEL
    assert "language" not in params
    assert params["file"][0] == filename and not file.file_path.exists()


@pytest.mark.parametrize("has_video", [False, True])
@pytest.mark.asyncio
async def test_webm_without_mime_uses_its_streams(api, monkeypatch, tmp_path, has_video):
    client, _ = api
    path = tmp_path / "telegram-download"
    path.write_bytes(b"mock webm")
    file = gpt.GeminiFile(path, filename="recording.webm")
    assert file.mime_type == "application/octet-stream"
    info = openai_media.MediaInfo(4, True, 320, 180, 0) if has_video else openai_media.MediaInfo(4, True)
    probe = AsyncMock(return_value=info)
    monkeypatch.setattr(openai_media, "probe", probe)

    async def write_media(path, *args, input_args=()):
        Path(args[-1]).write_bytes(str(input_args).encode("ascii"))

    ffmpeg = AsyncMock(side_effect=write_media)
    monkeypatch.setattr(openai_media, "_ffmpeg", ffmpeg)
    model = OpenAIResponsesModel("fake", "gpt-6-luna")
    model.add_file(file)

    await model.get_response("What happens in this recording?")

    probe.assert_awaited_once_with(path)
    client.audio.transcriptions.create.assert_awaited_once()
    audio_name, _, audio_mime = client.audio.transcriptions.create.await_args.kwargs["file"]
    parts = client.responses.create.await_args.kwargs["input"][0]["content"]
    assert sum(part["type"] == "input_image" for part in parts) == (2 if has_video else 0)
    assert ("Видео recording.webm" in parts[1]["text"]) is has_video
    assert (audio_name, audio_mime) == (("speech.mp3", "audio/mpeg") if has_video else ("recording.webm", "audio/webm"))
    assert ffmpeg.await_count == (3 if has_video else 0)
    assert not path.exists()


@pytest.mark.parametrize("duration,has_audio,expected_frames", [(2, False, 1), (12, True, 6), (600, True, 24)])
@pytest.mark.asyncio
async def test_video_samples_across_duration_and_followup_does_not_repeat_media(
    api,
    tmp_path,
    monkeypatch,
    duration,
    has_audio,
    expected_frames,
):
    client, _ = api
    operations = []
    monkeypatch.setattr(
        openai_media, "probe", AsyncMock(return_value=openai_media.MediaInfo(duration, has_audio, 640, 480, 0))
    )

    async def ffmpeg(path, *args, input_args=()):
        operations.append((args, input_args))
        Path(args[-1]).write_bytes(str(input_args).encode("ascii") or b"speech")

    monkeypatch.setattr(openai_media, "_ffmpeg", ffmpeg)
    first, second = OpenAIResponsesChat("fake", "gpt-6-luna"), OpenAIResponsesChat("fake", "gpt-6-luna")
    first.new_chat("Use short sentences")
    second.new_chat("Separate session")
    file = attachment(tmp_path, "circle.mp4", "video/mp4")
    file.telegram_id = "same-telegram-file"
    await first.send_message("What happens?", attachment=file, speaker="Alice")
    quoted = attachment(tmp_path, "circle.mp4", "video/mp4")
    quoted.telegram_id = file.telegram_id
    await first.send_message("And afterwards?", attachment=quoted, speaker="Bob")
    request = client.responses.create.call_args.kwargs
    assert "Use short sentences" in request["instructions"]
    parts = request["input"][0]["content"]
    assert "Alice" in parts[0]["text"] and "Bob" in request["input"][-1]["content"][0]["text"]
    frames = [part for part in parts if part["type"] == "input_image"]
    assert len(frames) == expected_frames
    assert all(part["detail"] == "low" for part in frames)
    assert any("Расшифровка речи" in part.get("text", "") for part in parts) is has_audio
    assert client.audio.transcriptions.create.await_count == int(has_audio)
    assert len(operations) == expected_frames + int(has_audio)
    assert not any(Path(args[-1]).exists() for args, _ in operations)
    for _, seek in operations[:expected_frames]:
        assert 0 < float(seek[1]) < duration
    await second.send_message("Different user")
    assert len(client.responses.create.call_args.kwargs["input"]) == 1
    assert not file.file_path.exists()


@pytest.mark.asyncio
async def test_quoted_attachment_is_sent_if_its_history_turn_is_pruned(api, tmp_path, monkeypatch):
    client, _ = api
    chat = OpenAIResponsesChat("fake", "gpt-6-luna")
    older = attachment(tmp_path, "older.png", "image/png", b"a" * 1200)
    older.telegram_id = "older"
    recent = attachment(tmp_path, "recent.png", "image/png", b"b" * 500)
    recent.telegram_id = "recent"
    await chat.send_message("Original question " + "x" * 300, attachment=older)
    await chat.send_message("More recent question", attachment=recent)

    monkeypatch.setattr(openai_provider, "MAX_HISTORY_BYTES", openai_provider._payload_size(chat._history) + 16)
    quoted = attachment(tmp_path, "older.png", "image/png", b"a" * 1200)
    quoted.telegram_id = "older"
    await chat.send_message("One more detail in the first image " + "x" * 125, attachment=quoted)

    request = client.responses.create.await_args.kwargs["input"]
    assert [item["role"] for item in request] == ["user", "assistant", "user"]
    assert request[0]["content"][1]["text"] == "Изображение: recent.png"
    assert request[-1]["content"][1]["text"] == "Изображение: older.png"
    assert request[-1]["content"][2]["type"] == "input_image"
    assert chat._attachment_ids == [{"recent"}, {"older"}]
    assert not quoted.file_path.exists()


@pytest.mark.asyncio
async def test_concurrent_turns_are_serialized(api):
    client, _ = api
    session = OpenAIResponsesChat("fake", "gpt-6-luna")
    enter = asyncio.Event()
    release = asyncio.Event()
    result = client.responses.create.return_value

    async def generate(**kwargs):
        if not enter.is_set():
            enter.set()
            await release.wait()
        else:
            assert len(kwargs["input"]) == 3
        return result

    client.responses.create.side_effect = generate
    first = asyncio.create_task(session.send_message("one"))
    await enter.wait()
    second = asyncio.create_task(session.send_message("two"))
    await asyncio.sleep(0)
    assert client.responses.create.await_count == 1
    release.set()
    await asyncio.gather(first, second)


@pytest.mark.asyncio
async def test_chat_album_sends_all_images_in_one_turn_and_rejects_an_oversized_batch_atomically(api, tmp_path):
    client, _ = api
    session = OpenAIResponsesChat("fake", "gpt-6-luna")
    images = [attachment(tmp_path, f"{index}.png", "image/png") for index in range(2)]

    await session.send_message("Compare these", attachments=images)

    client.responses.create.assert_awaited_once()
    content = client.responses.create.await_args.kwargs["input"][-1]["content"]
    assert [part["type"] for part in content] == [
        "input_text",
        "input_text",
        "input_image",
        "input_text",
        "input_image",
    ]
    assert [content[1]["text"], content[3]["text"]] == ["Изображение: 0.png", "Изображение: 1.png"]
    assert all(not file.file_path.exists() for file in images)

    queued = attachment(tmp_path, "queued.png", "image/png")
    session.add_file(queued)
    batch = [attachment(tmp_path, f"extra-{index}.png", "image/png") for index in range(4)]
    with pytest.raises(gpt.AIModelError, match="до 4 файлов"):
        await session.send_message("Too many", attachments=batch)

    assert session.files_to_upload == [queued] and queued.file_path.exists()
    assert all(not file.file_path.exists() for file in batch)
    client.responses.create.assert_awaited_once()
    session.close()


@pytest.mark.asyncio
async def test_duplicates_in_one_turn_transcribe_once(api, tmp_path, monkeypatch):
    client, _ = api
    monkeypatch.setattr(openai_media, "probe", AsyncMock(return_value=openai_media.MediaInfo(5, True)))
    model = OpenAIResponsesModel("fake", "gpt-6-luna")
    model.add_file(attachment(tmp_path, "one.ogg", "audio/ogg"))
    model.add_file(attachment(tmp_path, "two.ogg", "audio/ogg"))
    await model.get_response("Summarize")
    client.audio.transcriptions.create.assert_awaited_once()
    client.responses.create.assert_awaited_once()


@pytest.mark.parametrize("issue", ["duration", "ffmpeg", "transcribe", "cancel"])
@pytest.mark.asyncio
async def test_media_failure_cleans_original_and_never_uses_responses(api, tmp_path, monkeypatch, issue):
    client, _ = api
    file = attachment(tmp_path, "clip.mp4", "video/mp4")
    model = OpenAIResponsesModel("fake", "gpt-6-luna")
    model.add_file(file)
    monkeypatch.setattr(
        openai_media,
        "probe",
        AsyncMock(return_value=openai_media.MediaInfo(601 if issue == "duration" else 3, True, 640, 480, 0)),
    )
    intermediates = []

    async def ffmpeg(path, *args, **kwargs):
        dest = Path(args[-1])
        dest.write_bytes(b"partial")
        intermediates.append(dest)
        if issue == "ffmpeg":
            raise gpt.AIModelError("FFmpeg failed")
        if issue == "cancel":
            raise asyncio.CancelledError

    monkeypatch.setattr(openai_media, "_ffmpeg", ffmpeg)
    request = httpx2.Request("POST", "https://api.openai.com/v1/audio/transcriptions")
    client.audio.transcriptions.create.side_effect = openai.APIConnectionError(request=request)
    with pytest.raises(asyncio.CancelledError if issue == "cancel" else gpt.AIModelError):
        await model.get_response("Summarize")
    assert not file.file_path.exists() and not any(path.exists() for path in intermediates)
    client.responses.create.assert_not_awaited()


@pytest.mark.parametrize(
    "error_class,code,expected",
    [
        (openai.AuthenticationError, "invalid_api_key", gpt.APIKeyError),
        (openai.RateLimitError, "insufficient_quota", gpt.QuotaExceededError),
        (openai.RateLimitError, "rate_limit_exceeded", gpt.RateLimitError),
        (openai.NotFoundError, "model_not_found", gpt.AIModelError),
        (openai.BadRequestError, "invalid_file", gpt.AIModelError),
    ],
)
@pytest.mark.asyncio
async def test_api_errors_are_sanitized_and_not_retried(api, error_class, code, expected):
    client, _ = api
    status = {openai.AuthenticationError: 401, openai.RateLimitError: 429, openai.NotFoundError: 404}.get(
        error_class, 400
    )
    response = httpx2.Response(status, request=httpx2.Request("POST", "https://api.openai.com/v1/responses"))
    client.responses.create.side_effect = error_class("private traceback", response=response, body={"code": code})
    with pytest.raises(expected) as exc:
        await OpenAIResponsesModel("fake", "gpt-6-luna").get_response("test")
    assert "private" not in str(exc.value)
    client.responses.create.assert_awaited_once()


@pytest.mark.parametrize(
    "body,message",
    [
        ({}, "OpenAI запретил этот запрос"),
        ({"error": {"code": "unsupported_country_region_territory"}}, "региона подключения"),
        ({"code": "model_not_found"}, "нет доступа к выбранной модели"),
    ],
)
@pytest.mark.asyncio
async def test_responses_forbidden_errors_report_the_known_reason(api, body, message):
    client, _ = api
    response = httpx2.Response(403, request=httpx2.Request("POST", "https://api.openai.com/v1/responses"))
    client.responses.create.side_effect = openai.PermissionDeniedError(
        "private traceback", response=response, body=body
    )

    with pytest.raises(gpt.AIModelError, match=message):
        await OpenAIResponsesModel("fake", "gpt-6-luna").get_response("test")


@pytest.mark.asyncio
async def test_incomplete_response_preserves_text_with_notice(api):
    client, _ = api
    result = client.responses.create.return_value
    result.status = "incomplete"
    result.incomplete_details = SimpleNamespace(reason="max_output_tokens")
    answer = await OpenAIResponsesModel("fake", "gpt-6-luna").get_response("test")
    assert answer.startswith("Answer.") and "лимита" in answer


def telegram_message(**kwargs):
    return Message.model_validate({"message_id": 7, "date": 0, "chat": {"id": 1, "type": "private"}, **kwargs})


@pytest.mark.parametrize(
    "reply", [{"text": "old text"}, {"rich_message": {"blocks": [{"type": "paragraph", "text": "old text"}]}}]
)
@pytest.mark.asyncio
async def test_ask_and_chat_send_instructions_and_preserve_rich_markdown(api, monkeypatch, reply):
    from tg_bot.routers import gpt_router
    from tg_bot.services import ai_response

    client, _ = api
    monkeypatch.setattr(gpt_router, "AI_PROVIDER", "openai")
    monkeypatch.setattr(config, "AI_PROVIDER", "openai")
    monkeypatch.setattr(config, "OPENAI_API_KEY", "fake")
    monkeypatch.setattr(config, "OPENAI_MODEL", "gpt-6-luna")
    monkeypatch.setattr(config, "OPENAI_VERBOSITY", "medium")
    model = OpenAIResponsesChat("fake", "gpt-6-luna")
    model.new_chat("Use examples from the project.")
    monkeypatch.setattr(
        gpt_router, "ChatSessionManager", lambda: SimpleNamespace(get_chat=AsyncMock(return_value=model))
    )
    edit = AsyncMock()
    monkeypatch.setattr(Message, "edit_text", edit)
    monkeypatch.setattr(Message, "answer", AsyncMock(return_value=telegram_message(text="working")))
    monkeypatch.setattr(ai_response, "remember_response", AsyncMock())
    marker = "\ue200cite\ue202turn0search0\ue202turn0search1\ue201"
    markdown = (
        "## Findings\n\n**Main result.**\n\n| Model | Score |\n|---|---|\n"
        f"| Luna | **92** {marker} |\n\n"
        r"Formula: \(\frac{1}{2}\)."
        "\n\n"
        "1. Main point\n   - Detail\n\n[Report](https://example.com/report)"
    )
    output = client.responses.create.return_value.output[0].content[0]
    output.text = markdown
    result_start = markdown.index("**Main result.**")
    score_start = markdown.index("**92**")
    output.annotations = [
        SimpleNamespace(
            type="url_citation",
            start_index=result_start,
            end_index=result_start + len("**Main result.**"),
            url="https://example.com/methodology",
        ),
        SimpleNamespace(
            type="url_citation",
            start_index=score_start + len("**92** "),
            end_index=score_start + len(f"**92** {marker}"),
            url="https://example.com/score",
        ),
    ]
    expected_markdown = markdown.replace(
        "**Main result.**", "**Main result.** [1](https://example.com/methodology)"
    ).replace(f"**92** {marker} |", "**92** [2](https://example.com/score) |")
    expected_markdown = expected_markdown.replace(r"\(\frac{1}{2}\)", r"$\frac{1}{2}$")
    source = {"message_id": 6, "date": 0, "chat": {"id": 1, "type": "private"}, **reply}

    await gpt_router.handle_ask_gpt(telegram_message(text="/ask new question", reply_to_message=source))
    await gpt_router.handle_gpt_chat(telegram_message(text="new question", reply_to_message=source))
    await gpt_router.handle_gpt_chat(telegram_message(text="follow-up question"))
    assert client.responses.create.await_count == 3
    ask, first, follow_up = [call.kwargs for call in client.responses.create.await_args_list]
    for request in (ask, first, follow_up):
        assert "Use standard Markdown for mobile reading" in request["instructions"]
        assert "$...$ inline and $$...$$" in request["instructions"]
        assert "Video contains sampled frames" in request["instructions"]
        assert "Use web_search for current facts and to inspect requested public pages" in request["instructions"]
        assert request["text"] == {"verbosity": "medium"}
        assert request["store"] is False
        assert "previous_response_id" not in request
    for request in (ask, first):
        text = request["input"][0]["content"][0]["text"]
        assert "old text" in text and "new question" in text
    assert first["instructions"] == follow_up["instructions"]
    assert "Use examples from the project." in follow_up["instructions"]
    assert [item["role"] for item in follow_up["input"]] == ["user", "assistant", "user"]
    assert "follow-up question" in follow_up["input"][-1]["content"][0]["text"]
    assert edit.await_count == 3
    assert all(call.kwargs["rich_message"].markdown == expected_markdown for call in edit.await_args_list)


@pytest.mark.parametrize(
    "field,data,extension",
    [
        ("voice", {"duration": 2, "mime_type": "audio/ogg"}, ".ogg"),
        ("video_note", {"duration": 2, "length": 240}, ".mp4"),
        ("document", {"file_name": "audio.flac", "mime_type": "audio/flac"}, ".flac"),
        ("document", {"file_name": "clip.mp4", "mime_type": "video/mp4"}, ".mp4"),
    ],
)
@pytest.mark.asyncio
async def test_telegram_media_types_reach_shared_downloader(monkeypatch, tmp_path, field, data, extension):
    from aiogram import Bot

    from tg_bot.routers import gpt_router

    monkeypatch.setattr(gpt_router, "AI_PROVIDER", "openai")
    monkeypatch.setattr(gpt_router, "STORAGE_DIR", tmp_path)

    async def download(self, source, destination):
        destination.write(b"media")

    monkeypatch.setattr(Bot, "download", download)
    bot = Bot("123456:fake-token")
    message = Message.model_validate(
        {
            "message_id": 1,
            "date": 0,
            "chat": {"id": 1, "type": "private"},
            field: {"file_id": "test", "file_unique_id": "test", **data},
        },
        context={"bot": bot},
    )
    file = await gpt_router._download_attachment(message, message)
    assert file and file.filename and file.filename.endswith(extension)
    file.file_path.unlink()
    await bot.session.close()


@pytest.mark.asyncio
async def test_ffprobe_reports_streams_and_subprocess_errors(monkeypatch, tmp_path):
    process = SimpleNamespace(
        returncode=0,
        communicate=AsyncMock(
            return_value=(
                json.dumps(
                    {
                        "format": {"duration": "13.5"},
                        "streams": [
                            {"index": 0, "codec_type": "video", "width": 640, "height": 480},
                            {"index": 1, "codec_type": "audio"},
                        ],
                    }
                ).encode("ascii"),
                b"",
            )
        ),
    )
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    assert await openai_media.probe(tmp_path / "input.mp4") == openai_media.MediaInfo(13.5, True, 640, 480, 0)
    assert "-protocol_whitelist" in spawn.call_args.args
    process.returncode = 1
    with pytest.raises(gpt.AIModelError, match="FFmpeg"):
        await openai_media.probe(tmp_path / "input.mp4")


@pytest.mark.asyncio
async def test_installed_sdk_serializes_responses_and_transcription(monkeypatch, tmp_path):
    sdk_client = openai.AsyncOpenAI
    requests = []

    async def transport(request):
        requests.append(request)
        if request.url.path == "/v1/audio/transcriptions":
            body = await request.aread()
            assert b"gpt-transcribe" in body and b"test source" in body
            assert b'name="language"' not in body
            return httpx2.Response(200, json={"text": "Test transcript"})
        assert request.url.path == "/v1/responses"
        body = json.loads(await request.aread())
        assert body["model"] == "gpt-6-luna" and body["tools"][0]["type"] == "web_search"
        assert body["max_tool_calls"] == 6 and body["reasoning"]["effort"] == "medium"
        assert body["text"] == {"verbosity": "high"}
        assert body["max_output_tokens"] == 16384
        assert body["instructions"].startswith("You are a Telegram assistant using model gpt-6-luna.")
        assert "Test transcript" in body["input"][0]["content"][1]["text"]
        return httpx2.Response(
            200,
            json={
                "id": "resp_mock",
                "object": "response",
                "model": "gpt-6-luna",
                "created_at": 1,
                "status": "completed",
                "parallel_tool_calls": False,
                "tool_choice": "auto",
                "tools": [],
                "output": [
                    {
                        "type": "message",
                        "id": "msg_mock",
                        "role": "assistant",
                        "status": "completed",
                        "content": [{"type": "output_text", "annotations": [], "text": "Mock summary"}],
                    }
                ],
            },
        )

    def client(**kwargs):
        return sdk_client(http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(transport)), **kwargs)

    monkeypatch.setattr(openai_provider.openai, "AsyncOpenAI", client)
    monkeypatch.setattr(openai_media, "probe", AsyncMock(return_value=openai_media.MediaInfo(7, True)))
    monkeypatch.setattr(config, "OPENAI_WEB_SEARCH_ENABLED", True)
    monkeypatch.setattr(config, "OPENAI_MAX_TOOL_CALLS", 6)
    monkeypatch.setattr(config, "OPENAI_REASONING_EFFORT", "medium")
    monkeypatch.setattr(config, "OPENAI_VERBOSITY", "high")
    monkeypatch.setattr(config, "OPENAI_MAX_OUTPUT_TOKENS", 16384)
    monkeypatch.setattr(config, "OPENAI_TRANSCRIPTION_MODEL", "gpt-transcribe")
    model = OpenAIResponsesModel("mock-key", "gpt-6-luna")
    model.add_file(attachment(tmp_path, "voice.ogg", "audio/ogg"))
    assert await model.get_response("Summarize") == "Mock summary"
    assert len(requests) == 2
