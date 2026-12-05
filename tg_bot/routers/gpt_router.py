import io
import mimetypes
import tempfile
from pathlib import Path

import aiofiles
import ujson
from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import Audio, Document, Message, PhotoSize, Video, VideoNote, Voice

from core.config import AI_PROVIDER, STORAGE_DIR
from core.logger import logger
from tg_bot.services.ai_gifs import CONTEXT_GIF_PROMPT, read_gif_response, send_context_gif
from tg_bot.services.ai_response import send_ai_response
from tg_bot.services.gpt import (
    AIModelError,
    APIKeyError,
    GeminiChatModel,
    GeminiFile,
    ModelOverloadedError,
    QuotaExceededError,
    RateLimitError,
    UnexpectedResponseError,
    create_ai_chat,
    create_ai_model,
)
from tg_bot.services.gptchat_manager import ChatSessionManager
from tg_bot.services.message_context import extract_message_text, extract_reply_context
from tg_bot.services.openai_media import MAX_TELEGRAM_FILE_BYTES
from tg_bot.services.pastebin import upload_to_pastebin

router = Router()

WHITELIST_PATH = STORAGE_DIR / "whitelist_gpt.json"


def load_whitelist(file_path=WHITELIST_PATH):
    try:
        with open(file_path, "r") as file:
            return ujson.load(file)
    except FileNotFoundError:
        return {}


async def save_whitelist(data, file_path=WHITELIST_PATH):
    async with aiofiles.open(file_path, "w") as file:
        await file.write(ujson.dumps(data, indent=4))


whitelist = load_whitelist()

# --- Поддерживаемые MIME-типы (вынесены для удобства) ---
SUPPORTED_MIMES = {
    "document": ["text/plain", "application/pdf"],
    "photo": ["image/jpeg", "image/png", "image/webp"],
    "audio": [
        "audio/aac",
        "audio/flac",
        "audio/mp3",
        "audio/m4a",
        "audio/mpeg",
        "audio/mpga",
        "audio/mp4",
        "audio/opus",
        "audio/pcm",
        "audio/wav",
        "audio/webm",
    ],
    "video": [
        "video/x-flv",
        "video/quicktime",
        "video/mpeg",
        "video/mpegps",
        "video/mpg",
        "video/mp4",
        "video/webm",
        "video/wmv",
        "video/3gpp",
        "video/avi",
    ],
}


class _LimitedDownload(io.BufferedWriter):
    def write(self, data, /):
        if self.tell() + len(memoryview(data)) > MAX_TELEGRAM_FILE_BYTES:
            raise AIModelError("Для бота доступны вложения размером до 20 МБ.")
        return super().write(data)


async def _download_attachment(message: Message, source: Message) -> GeminiFile | None:
    media: Document | PhotoSize | Audio | Voice | Video | VideoNote
    if source.document:
        media, kind, extension = source.document, "document", ""
    elif source.photo:
        media, kind, extension = source.photo[-1], "photo", ".jpg"
    elif source.audio:
        media, kind, extension = source.audio, "audio", ".mp3"
    elif source.voice and AI_PROVIDER == "openai":
        media, kind, extension = source.voice, "audio", ".ogg"
    elif source.video:
        media, kind, extension = source.video, "video", ".mp4"
    elif source.video_note and AI_PROVIDER == "openai":
        media, kind, extension = source.video_note, "video", ".mp4"
    else:
        return None

    mime = getattr(media, "mime_type", None)
    if kind == "photo":
        mime = "image/jpeg"
    elif source.voice and media is source.voice:
        mime = mime or "audio/ogg"
    elif source.video_note and media is source.video_note:
        mime = "video/mp4"
    extension = (mimetypes.guess_extension(mime) if mime else None) or extension
    filename = getattr(media, "file_name", None) or f"{kind}{extension}"
    if AI_PROVIDER == "openai":
        from tg_bot.services.openai_provider import supports_attachment

        if not supports_attachment(filename, mime):
            raise AIModelError("Формат вложения не поддерживается OpenAI.")
    elif mime not in SUPPORTED_MIMES[kind]:
        raise AIModelError("Формат вложения не поддерживается Gemini.")

    if media.file_size is not None and media.file_size > MAX_TELEGRAM_FILE_BYTES:
        raise AIModelError("Для бота доступны вложения размером до 20 МБ.")
    bot = message.bot
    if bot is None:
        raise AIModelError("Не удалось получить вложение Telegram.")
    with tempfile.NamedTemporaryFile(delete=False, dir=STORAGE_DIR) as temporary:
        path = Path(temporary.name)
    try:
        with _LimitedDownload(path.open("wb", buffering=0)) as destination:
            await bot.download(media, destination=destination)
        return GeminiFile(path, mime, filename, media.file_unique_id)
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def _with_reply_context(question: str, reply: str) -> str:
    if not reply:
        return question
    return f"Контекст из предыдущего сообщения:\n---\n{reply}\n---\n\n{question}"


async def _report_error(message: Message, error: Exception, placeholder: Message | None = None) -> None:
    if isinstance(error, APIKeyError):
        text = "Ошибка: отсутствует или неверен API-ключ выбранного провайдера."
    elif isinstance(error, QuotaExceededError):
        text = f"Провайдер {AI_PROVIDER} недоступен: исчерпана квота или баланс."
    elif isinstance(error, RateLimitError):
        text = "Превышен лимит запросов. Попробуйте позже."
    elif isinstance(error, ModelOverloadedError):
        text = "Модель временно перегружена. Попробуйте позже."
    elif isinstance(error, UnexpectedResponseError):
        text = "Не удалось получить корректный ответ от модели."
    elif isinstance(error, AIModelError):
        text = str(error) if AI_PROVIDER == "openai" else "Не удалось обработать запрос Gemini."
    else:
        logger.warning("AI handler error: provider={}, type={}", AI_PROVIDER, type(error).__name__)
        text = "Не удалось обработать запрос."
    if placeholder is not None:
        await placeholder.edit_text(text)
    else:
        await message.answer(text)


@router.message(Command("ask"))
async def handle_ask_gpt(message: Message):
    attachment = None
    placeholder = None
    try:
        parts = (message.text or message.caption or "").split(maxsplit=1)
        question = parts[1] if len(parts) > 1 else ""
        reply = await extract_reply_context(message)
        source = message.reply_to_message or message
        attachment = await _download_attachment(message, source)
        if attachment is None and source is not message:
            attachment = await _download_attachment(message, message)
        if attachment is not None and not question:
            question = "Проанализируй прикреплённый файл."
        prompt = _with_reply_context(question, reply)
        if not prompt.strip():
            await message.answer("Использование: /ask <вопрос> или /ask в ответ на сообщение с вложением.")
            return

        model = create_ai_model()
        if attachment is not None:
            model.add_file(attachment)
        placeholder = await message.answer("Анализирую... Пожалуйста, подождите.")
        answer, gif = read_gif_response(await model.get_response(prompt.strip(), CONTEXT_GIF_PROMPT))
        await send_ai_response(message, placeholder, answer)
        await send_context_gif(message, gif)
    except Exception as error:
        await _report_error(message, error, placeholder)
    finally:
        if attachment is not None:
            attachment.file_path.unlink(missing_ok=True)


@router.message(Command("chat"))
async def start_session(message: Message):
    chat_id = message.chat.id
    manager = ChatSessionManager()
    if await manager.get_chat(chat_id):
        await message.answer("Вы уже в чате. Продолжайте диалог.")
        return
    try:
        model = create_ai_chat()
        parts = (message.text or "").split(maxsplit=1)
        preferences = CONTEXT_GIF_PROMPT
        if len(parts) > 1:
            preferences += f"\n\nДополнительные предпочтения пользователя (после правил выше):\n{parts[1]}"
        model.new_chat(preferences)
        await manager.create_chat(chat_id, model)
    except Exception as error:
        await _report_error(message, error)
        return
    await message.answer(
        "Чат создан! Можете начать общение.\n"
        "Сессия автоматически удаляется после 20 минут бездействия (макс. 8 сессий).\n"
        "Вы можете добавить системный промпт после '/chat'"
    )


# --- Хендлер для команды /stopchat ---
@router.message(Command("stopchat"))
async def stop_session(message: Message):
    chat_id = message.chat.id
    chat_manager = ChatSessionManager()

    if await chat_manager.get_chat(chat_id):
        await chat_manager.remove_chat(chat_id)
        await message.answer("Чат остановлен!")


# --- Хендлер для команды /add_me_as ---
@router.message(Command("add_me_as"))
async def add_user_to_whitelist(message: Message):
    text_input = message.text.split(maxsplit=1) if message.text else ""
    if len(text_input) < 2 or not message.from_user:
        await message.reply("Использование: /add_me_as <имя>")
        return
    custom_name = text_input[1]
    if message.chat.id not in whitelist:
        whitelist[message.chat.id] = {}
    whitelist[message.chat.id][message.from_user.id] = custom_name
    await save_whitelist(whitelist)
    await message.reply(f"Пользователь '{custom_name}' (ID: {message.from_user.id}) добавлен в белый список.")


# --- Хендлер для обработки сообщений в чате (текст, документы, фото, аудио, видео) ---
@router.message(
    (F.text & ~F.text.startswith("/"))
    | (F.caption & ~F.caption.startswith("/"))
    | F.document
    | F.photo
    | F.audio
    | F.video
    | F.rich_message
    | F.voice
    | F.video_note
)
async def handle_gpt_chat(message: Message):
    text = extract_message_text(message)
    if text.startswith("/"):
        return
    manager = ChatSessionManager()
    session = await manager.get_chat(message.chat.id)
    if session is None:
        return
    if AI_PROVIDER == "openai":
        from tg_bot.services.openai_provider import OpenAIResponsesChat

        if not isinstance(session, OpenAIResponsesChat):
            return
    elif not isinstance(session, GeminiChatModel):
        return

    attachment = None
    placeholder = None
    queued = False
    try:
        attachment = await _download_attachment(message, message)
        if (
            AI_PROVIDER == "openai"
            and attachment is None
            and text
            and message.reply_to_message
            and not session.files_to_upload
        ):
            # An explicitly quoted attachment can be analysed without posting it again.
            attachment = await _download_attachment(message, message.reply_to_message)
        if not text:
            if attachment is not None:
                session.add_file(attachment)
                queued = True
                await message.reply("Файл получен. Отправьте вопрос для обработки.")
            return

        user = message.from_user
        speaker = whitelist.get(message.chat.id, {}).get(user.id, user.full_name) if user else "Участник чата"
        pastebin = text.rstrip().endswith("pastebin")
        if pastebin:
            text = text.rstrip()[: -len("pastebin")].strip()
        prompt = _with_reply_context(text, await extract_reply_context(message))
        placeholder = await message.answer("Обрабатываю... Пожалуйста, подождите.")
        if isinstance(session, GeminiChatModel):
            answer = await session.send_message(f"{speaker}: {prompt}", attachment=attachment)
        else:
            answer = await session.send_message(prompt, attachment=attachment, speaker=speaker)
        answer, gif = read_gif_response(answer)
        if pastebin:
            link = await upload_to_pastebin(answer)
            await placeholder.edit_text(f"Ответ загружен: {link}")
        else:
            await send_ai_response(message, placeholder, answer)
        await send_context_gif(message, gif)
    except Exception as error:
        await _report_error(message, error, placeholder)
    finally:
        if attachment is not None and not queued:
            attachment.file_path.unlink(missing_ok=True)
