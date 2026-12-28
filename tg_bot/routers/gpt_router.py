import io
import mimetypes
import tempfile
from collections.abc import Iterable
from pathlib import Path

import aiofiles
import ujson
from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import Audio, Document, Message, PhotoSize, Video, VideoNote, Voice

from core.config import AI_PROVIDER, STORAGE_DIR
from core.logger import logger
from tg_bot.services.ai_gifs import ASK_GIF_PROMPT, CONTEXT_GIF_PROMPT, read_gif_response, send_context_gif
from tg_bot.services.ai_response import remove_placeholder, send_ai_response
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
from tg_bot.services.media_group_collector import MediaGroupCollector
from tg_bot.services.message_context import (
    extract_message_text,
    extract_reply_context,
    incoming_album,
    rich_photos,
    sent_post_context,
)
from tg_bot.services.openai_media import MAX_TELEGRAM_FILE_BYTES
from tg_bot.services.pastebin import upload_to_pastebin
from tg_bot.services.telegram_albums import AlbumAttachment, MediaSource, telegram_albums

router = Router()
media_collector = MediaGroupCollector()
router.message.outer_middleware(media_collector)

WHITELIST_PATH = STORAGE_DIR / "whitelist_gpt.json"


def load_whitelist(file_path=WHITELIST_PATH):
    try:
        with open(file_path) as file:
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


def _attachment_info(
    source: MediaSource,
) -> tuple[Document | PhotoSize | Audio | Voice | Video | VideoNote | AlbumAttachment, str, str] | None:
    if isinstance(source, AlbumAttachment):
        return source, source.kind, ".jpg" if source.photo else ""
    if source.document:
        return source.document, "document", ""
    if source.photo:
        return source.photo[-1], "photo", ".jpg"
    if source.audio:
        return source.audio, "audio", ".mp3"
    if source.voice and AI_PROVIDER == "openai":
        return source.voice, "audio", ".ogg"
    if source.video:
        return source.video, "video", ".mp4"
    if source.video_note and AI_PROVIDER == "openai":
        return source.video_note, "video", ".mp4"
    return None


async def _download_attachment(message: Message, source: MediaSource) -> GeminiFile | None:
    info = _attachment_info(source)
    if info is None:
        return None
    media, kind, extension = info
    mime = getattr(media, "mime_type", None)
    if kind == "photo":
        mime = "image/jpeg"
    elif isinstance(media, Voice):
        mime = mime or "audio/ogg"
    elif isinstance(media, VideoNote):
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
            if isinstance(media, AlbumAttachment):
                downloaded = await telegram_albums.download(media, destination)
            else:
                await bot.download(media, destination=destination)
                downloaded = True
        if not downloaded:
            path.unlink(missing_ok=True)
            return None
        return GeminiFile(path, mime, filename, media.file_unique_id, source.media_group_id, source.message_id)
    except BaseException:
        path.unlink(missing_ok=True)
        raise


class _AlbumUnavailable(AIModelError):
    def __init__(self) -> None:
        super().__init__("Не удалось получить все фото. Перешли альбом целиком мне в личку с подписью и повтори /ask.")


async def _download_attachments(message: Message, sources: tuple[MediaSource, ...]) -> list[GeminiFile]:
    # A large companion video should not prevent a reply to the photos in its album.
    group = sources[0].media_group_id if sources else None
    same_group = group and all(item.media_group_id == group for item in sources)
    photos = tuple(item for item in sources if item.photo)
    reply = message.reply_to_message
    quoted_photos = (
        same_group
        and photos
        and reply
        and reply.photo
        and (group == reply.media_group_id or any(item.message_id == reply.message_id for item in photos))
    )
    if quoted_photos:
        sources = tuple(
            item
            for item in sources
            if item.photo
            or (info := _attachment_info(item)) is None
            or (info[0].file_size or 0) <= MAX_TELEGRAM_FILE_BYTES
        )
    if AI_PROVIDER == "openai" and len(sources) > 1:
        from tg_bot.services.openai_provider import MAX_ALBUM_PHOTOS, MAX_ATTACHMENTS

        if quoted_photos and len(sources) > MAX_ATTACHMENTS:
            sources = photos
        album = same_group and len(sources) == len(photos)
        limit = MAX_ALBUM_PHOTOS if album else MAX_ATTACHMENTS
        if len(sources) > limit:
            raise AIModelError(f"OpenAI принимает до {limit} вложений в одном запросе.")
    attachments = []
    try:
        total_size = 0
        for source in sources:
            attachment = await _download_attachment(message, source)
            if attachment is None:
                if isinstance(source, AlbumAttachment):
                    if source.photo:
                        raise _AlbumUnavailable()
                    continue
                if len(sources) > 1:
                    raise AIModelError("В альбоме есть вложение неподдерживаемого типа.")
                continue
            attachments.append(attachment)
            if AI_PROVIDER == "openai" and len(sources) > 1:
                total_size += attachment.file_path.stat().st_size
                if total_size > MAX_TELEGRAM_FILE_BYTES:
                    raise AIModelError("Общий размер вложений для OpenAI превышает 20 МБ.")
        return attachments
    except BaseException:
        for attachment in attachments:
            attachment.file_path.unlink(missing_ok=True)
        raise


def _album_text(messages: Iterable[MediaSource]) -> str:
    texts = dict.fromkeys(
        (item.caption if isinstance(item, AlbumAttachment) else extract_message_text(item)).strip() for item in messages
    )
    return "\n".join(filter(None, texts))


def _partial_album(members: tuple[MediaSource, ...]) -> bool:
    return len(members) == 1 and bool(members[0].photo and members[0].media_group_id)


async def _reply_context(message: Message) -> tuple[tuple[MediaSource, ...], str]:
    source = message.reply_to_message
    if source is None:
        return (), await extract_reply_context(message)
    if source.bot is None and message.bot is not None:
        source = source.model_copy().as_(message.bot)
    local = await media_collector.members(source)
    sources: tuple[MediaSource, ...]
    post = await sent_post_context(source)
    if post is not None:
        photos, text = post
        if source.photo:
            members = {item.message_id: item for item in (*local, *photos)}
            sources = tuple(members[mid] for mid in sorted(members))
        else:
            sources = photos
        text = text or extract_message_text(source)
    else:
        local = await incoming_album(source, local)
        if _partial_album(local):
            # A quick /ask may precede the original updates or their Redis writes.
            live = await media_collector.members(source, wait_for_start=True)
            local = await incoming_album(source, live)
        sources = await telegram_albums.complete(source, local) if source.chat.id == message.chat.id else local
        text = _album_text(sources) or await extract_reply_context(message)
    if source.media_group_id or len(sources) > 1:
        logger.info(
            "Telegram reply album: cached={}, available={}, photos={}, caption={}",
            len(local),
            len(sources),
            sum(bool(item.photo) for item in sources),
            bool(text),
        )
    if _partial_album(sources):
        raise _AlbumUnavailable()
    if message.quote and message.quote.text and message.quote.text != text:
        text = f"{text}\n\nВыделенная цитата: {message.quote.text}"
    return sources, text


def _media_sources(*messages: MediaSource) -> tuple[MediaSource, ...]:
    sources: list[MediaSource] = []
    for item in messages:
        if (
            isinstance(item, AlbumAttachment)
            or item.photo
            or item.video
            or item.document
            or item.audio
            or item.voice
            or item.video_note
        ):
            sources.append(item)
        elif item.rich_message:
            photos = list(rich_photos(item.rich_message.blocks))
            group = f"rich:{item.message_id}" if len(photos) > 1 else None
            sources.extend(item.model_copy(update={"photo": [photo], "media_group_id": group}) for photo in photos)
    return tuple(sources)


def _with_reply_context(question: str, reply: str, partial: bool = False) -> str:
    if partial:
        question += "\n\n[Доступна только часть альбома. Кратко укажи это и ответь по доступным данным.]"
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
    elif isinstance(error, _AlbumUnavailable):
        text = str(error)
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
async def handle_ask_gpt(message: Message, media_album: tuple[Message, ...] = ()):
    attachments: list[GeminiFile] = []
    placeholder = None
    try:
        parts = (message.text or message.caption or "").split(maxsplit=1)
        question = parts[1] if len(parts) > 1 else ""
        other_captions = _album_text(item for item in media_album if item.message_id != message.message_id)
        question = "\n".join(filter(None, (question, other_captions)))
        reply_sources, reply = await _reply_context(message)
        if _partial_album(media_album):
            raise _AlbumUnavailable()
        sources = _media_sources(*reply_sources, *(media_album or (message,)))
        attachments = await _download_attachments(message, sources)
        partial = len(attachments) < len(sources)
        if attachments and not question:
            question = "Проанализируй альбом." if len(attachments) > 1 else "Проанализируй прикреплённый файл."
        prompt = _with_reply_context(question, reply, partial)
        if not prompt.strip():
            await message.answer("Использование: /ask <вопрос> или /ask в ответ на сообщение с вложением.")
            return

        model = create_ai_model()
        for attachment in attachments:
            model.add_file(attachment)
        placeholder = await message.answer("Анализирую... Пожалуйста, подождите.")
        answer, gif = read_gif_response(await model.get_response(prompt.strip(), ASK_GIF_PROMPT), allow_gif_only=True)
        if gif and not answer:
            if await send_context_gif(message, gif):
                await remove_placeholder(placeholder)
            else:
                await placeholder.edit_text("Не удалось отправить реакцию.")
        else:
            await send_ai_response(message, placeholder, answer)
            await send_context_gif(message, gif)
    except Exception as error:
        await _report_error(message, error, placeholder)
    finally:
        for attachment in attachments:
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
async def handle_gpt_chat(message: Message, media_album: tuple[Message, ...] = ()):
    text = _album_text(media_album) if media_album else extract_message_text(message)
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

    attachments: list[GeminiFile] = []
    placeholder = None
    queued = False
    try:
        reply_sources, reply = await _reply_context(message) if text else ((), "")
        if _partial_album(media_album):
            raise _AlbumUnavailable()
        reply_media = _media_sources(*reply_sources)
        reply_file_ids = frozenset(
            info[0].file_unique_id for source in reply_media if (info := _attachment_info(source)) is not None
        )
        sources = reply_media + _media_sources(*(media_album or (message,)))
        if reply_sources and session.files_to_upload:
            queued_ids = {file.telegram_id for file in session.files_to_upload if file.telegram_id}
            sources = tuple(
                item
                for item in sources
                if (info := _attachment_info(item)) is None or info[0].file_unique_id not in queued_ids
            )
        attachments = await _download_attachments(message, sources)
        partial = len(attachments) < len(sources)
        if not text:
            if attachments:
                session.add_files(attachments)
                queued = True
                notice = "Альбом получен." if len(attachments) > 1 else "Файл получен."
                await message.reply(f"{notice} Отправьте вопрос для обработки.")
            return

        user = message.from_user
        speaker = whitelist.get(message.chat.id, {}).get(user.id, user.full_name) if user else "Участник чата"
        pastebin = text.rstrip().endswith("pastebin")
        if pastebin:
            text = text.rstrip()[: -len("pastebin")].strip()
        prompt = _with_reply_context(text, reply, partial)
        placeholder = await message.answer("Обрабатываю... Пожалуйста, подождите.")
        single = attachments[0] if len(attachments) == 1 else None
        album_files = attachments if len(attachments) > 1 else ()
        if isinstance(session, GeminiChatModel):
            answer = await session.send_message(
                f"{speaker}: {prompt}", attachment=single, attachments=album_files, reply_file_ids=reply_file_ids
            )
        else:
            answer = await session.send_message(
                prompt, attachment=single, attachments=album_files, speaker=speaker, reply_file_ids=reply_file_ids
            )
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
        if not queued:
            for attachment in attachments:
                attachment.file_path.unlink(missing_ok=True)
