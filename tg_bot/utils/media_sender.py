import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, cast

from aiogram.types import (
    FSInputFile,
    InputMediaAudio,
    InputMediaDocument,
    InputMediaPhoto,
    MediaUnion,
    Message,
)

from core.logger import logger
from core.memory import MAX_MEDIA_BYTES, cleanup_paths
from tg_bot.services.message_context import remember_sent_post
from tg_bot.utils.telegram_text import CAPTION_LIMIT, MESSAGE_LIMIT, TelegramText, split_text

if TYPE_CHECKING:
    from tg_bot.downloaders.spotify import TrackInfo


class MediaSender:
    """Простой отправщик медиа без логики форматирования."""

    IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
    VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".ts", ".mpeg", ".mpg"}
    AUDIO_EXTS = {".mp3", ".wav", ".ogg", ".m4a", ".flac", ".opus"}

    @staticmethod
    async def send(
        message: Message,
        files: list[Path],
        caption: str | TelegramText | None = None,
        *,
        spotify_tracks: list[TrackInfo] | None = None,
        **_: object,
    ) -> bool:
        caption = caption if isinstance(caption, TelegramText) else TelegramText(caption or "")
        try:
            sendable = []
            for path in files:
                try:
                    if path.stat().st_size > MAX_MEDIA_BYTES:
                        logger.warning(f"Skip {path.name}: {path.stat().st_size / (1024 * 1024):.1f}MB > 50MB")
                        continue
                except OSError:
                    continue
                sendable.append(path)

            caption_parts = split_text(caption, first_limit=CAPTION_LIMIT if sendable else MESSAGE_LIMIT)
            post: list[Message] = []
            if not files:
                for part in caption_parts:
                    post.append(await message.reply(**part.message_args()))
                await remember_sent_post(post, caption.text)
                return bool(caption_parts)

            audio_metadata = {track.local_path: track for track in spotify_tracks or ()}
            audio_covers = {track.local_cover_path for track in audio_metadata.values()}
            images = [f for f in sendable if f.suffix.lower() in MediaSender.IMAGE_EXTS and f not in audio_covers]
            videos = [f for f in sendable if f.suffix.lower() in MediaSender.VIDEO_EXTS]
            audio = [f for f in sendable if f.suffix.lower() in MediaSender.AUDIO_EXTS]
            docs = [
                f
                for f in sendable
                if f.suffix.lower() not in (MediaSender.IMAGE_EXTS | MediaSender.VIDEO_EXTS | MediaSender.AUDIO_EXTS)
            ]

            caption_used = False

            if images:
                post = await MediaSender._send_images(
                    message, images, caption_parts[0] if caption_parts else None, caption.text
                )
                caption_used = True

            if videos:
                first_caption = caption_parts[0] if caption_parts and not caption_used else None
                await MediaSender._send_videos(message, videos, first_caption)
                caption_used = True

            if audio:
                first_caption = caption_parts[0] if caption_parts and not caption_used else None
                await MediaSender._send_audio(message, audio, first_caption, audio_metadata)
                caption_used = True

            if docs:
                first_caption = caption_parts[0] if caption_parts and not caption_used else None
                await MediaSender._send_documents(message, docs, first_caption)
                caption_used = True

            if not sendable and files:
                await message.reply("Файл больше 50 МБ, Telegram его не примет. Скачиваю только то, что влезает.")

            continuations = caption_parts[1:] if caption_used else caption_parts
            if continuations:
                for part in continuations:
                    post.append(await message.reply(**part.message_args()))
                await remember_sent_post(post, caption.text)

            return True

        except Exception as e:
            logger.error(f"Error sending media: {e}")
            return False
        finally:
            cleanup_paths(files)

    @staticmethod
    async def _send_images(
        message: Message, images: list[Path], caption: TelegramText | None, full_text: str
    ) -> list[Message]:
        first_batch: list[Message] = []
        for i in range(0, len(images), 10):
            chunk = images[i : i + 10]
            caption_args = caption.caption_args() if i == 0 and caption else {}
            if len(chunk) == 1:
                sent = [await message.reply_photo(FSInputFile(chunk[0]), **caption_args)]
            else:
                media_group = [InputMediaPhoto(media=FSInputFile(chunk[0]), **caption_args)]
                media_group.extend(InputMediaPhoto(media=FSInputFile(img)) for img in chunk[1:])
                sent = list(await message.reply_media_group(media=cast(list[MediaUnion], media_group)))

            # Make the album available before sending other files or waiting between batches.
            await remember_sent_post(sent, full_text)
            if i == 0:
                first_batch = sent

            if i + 10 < len(images):
                await asyncio.sleep(5)
        return first_batch

    @staticmethod
    async def _send_videos(message: Message, videos: list[Path], caption: TelegramText | None):
        for idx, video in enumerate(videos):
            caption_args = caption.caption_args() if idx == len(videos) - 1 and caption else {}
            await message.reply_video(
                FSInputFile(video),
                supports_streaming=True,
                **caption_args,
            )

    @staticmethod
    async def _send_audio(
        message: Message, audio: list[Path], caption: TelegramText | None, metadata: dict[Path, TrackInfo]
    ):
        for i in range(0, len(audio), 10):
            chunk = audio[i : i + 10]
            media_group = []

            for index, path in enumerate(chunk, start=i):
                track = metadata.get(path)
                cover_path = track.local_cover_path if track else path.parent / f"{path.parent.name}.jpg"
                thumbnail = FSInputFile(cover_path) if cover_path and cover_path.is_file() else None
                caption_args = caption.caption_args() if index == 0 and caption else {}
                media_group.append(
                    InputMediaAudio(
                        media=FSInputFile(path),
                        title=track.title if track else None,
                        performer=track.artist if track else None,
                        thumbnail=thumbnail,
                        **caption_args,
                    )
                )

            if len(media_group) == 1:
                item = media_group[0]
                await message.reply_audio(
                    item.media,
                    caption=item.caption,
                    caption_entities=item.caption_entities,
                    parse_mode=None,
                    title=item.title,
                    performer=item.performer,
                    thumbnail=cast(FSInputFile | None, item.thumbnail),
                )
            else:
                await message.reply_media_group(media=cast(list[MediaUnion], media_group))

            if i + 10 < len(audio):
                await asyncio.sleep(5)

    @staticmethod
    async def _send_documents(message: Message, docs: list[Path], caption: TelegramText | None):
        for i in range(0, len(docs), 10):
            chunk = docs[i : i + 10]
            caption_args = caption.caption_args() if i == 0 and caption else {}
            if len(chunk) == 1:
                await message.reply_document(FSInputFile(chunk[0]), **caption_args)
            else:
                media_group = [InputMediaDocument(media=FSInputFile(chunk[0]), **caption_args)]
                media_group.extend(InputMediaDocument(media=FSInputFile(doc)) for doc in chunk[1:])
                await message.reply_media_group(media=cast(list[MediaUnion], media_group))

            if i + 10 < len(docs):
                await asyncio.sleep(5)


media_sender = MediaSender()
