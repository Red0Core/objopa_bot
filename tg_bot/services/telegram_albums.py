"""Fetch only the missing members of a quoted Telegram album under the bot's own identity."""

import asyncio
from dataclasses import dataclass
from time import monotonic
from typing import BinaryIO

from aiogram.types import Message
from telethon import TelegramClient, errors, types, utils
from telethon.sessions import MemorySession

from core.config import API_HASH, API_ID, TOKEN_BOT
from core.logger import logger


@dataclass(frozen=True, slots=True)
class AlbumAttachment:
    """A missing file that has no Bot API file_id. Its reference lives only for this request."""

    message_id: int
    media_group_id: str
    caption: str
    file_unique_id: str
    file_size: int | None
    mime_type: str
    file_name: str | None
    kind: str
    media: types.MessageMediaPhoto | types.MessageMediaDocument
    thumb: str | None = None

    @property
    def photo(self) -> bool:
        return self.kind == "photo"


type MediaSource = Message | AlbumAttachment


def _attachment(item: types.Message) -> AlbumAttachment | None:
    media = item.media
    thumb = None
    if isinstance(media, types.MessageMediaPhoto) and isinstance(media.photo, types.Photo):
        # A live photo can also have a video rendition. Select the largest still explicitly.
        size = max(
            (
                s
                for s in media.photo.sizes
                if isinstance(s, (types.PhotoSize, types.PhotoSizeProgressive, types.PhotoCachedSize))
            ),
            key=lambda s: s.w * s.h,
            default=None,
        )
        if size is None:
            return None
        thumb = size.type
        kind = "photo"
    elif isinstance(media, types.MessageMediaDocument) and isinstance(media.document, types.Document):
        kind = "video" if item.video else "audio" if item.audio else "document"
    else:
        return None
    return AlbumAttachment(
        message_id=item.id,
        media_group_id=str(item.grouped_id),
        caption=item.message or "",
        file_unique_id=f"mt:{item.chat_id}:{item.id}:{item.file.media.id}",
        file_size=item.file.size,
        mime_type=item.file.mime_type,
        file_name=item.file.name,
        kind=kind,
        media=media,
        thumb=thumb,
    )


async def _lookup(
    client: TelegramClient, source: Message, group: str | None, known_ids: set[int]
) -> list[types.Message]:
    chat_id, mid = source.chat.id, source.message_id
    raw_id, peer_type = utils.resolve_id(chat_id)
    if peer_type is types.PeerChannel:
        # InputPeerChannel(id, 0) skips Telethon's cache and channels.getChannels lookup.
        try:
            peer = await client.get_input_entity(types.PeerChannel(raw_id))
        except ValueError, errors.ChannelInvalidError:
            if not source.chat.username:
                raise
            peer = await client.get_input_entity("@" + source.chat.username)
        # A public username can move to a different chat.
        if utils.get_peer_id(peer) != chat_id:
            raise ValueError("Resolved a different Telegram channel")
    elif peer_type is types.PeerChat:
        peer = types.InputPeerChat(raw_id)
    else:
        peer = types.InputPeerUser(raw_id, 0)

    if not group:
        # A reply can omit media_group_id. Check only the anchor for ordinary photos.
        anchor = await client.get_messages(peer, ids=mid)
        if not anchor or anchor.chat_id != chat_id or anchor.id != mid or not anchor.grouped_id:
            return []
        group = str(anchor.grouped_id)

    # Private chats and basic groups share their message ID sequence across dialogs.
    radius = 19 if peer_type is types.PeerChannel else 49
    ids = range(max(1, mid - radius), min(2**31, mid + radius + 1))
    batch = await client.get_messages(peer, ids=sorted(known_ids.union(ids)))
    matches = {m.id: m for m in batch if m and m.chat_id == chat_id and m.grouped_id and str(m.grouped_id) == group}
    if mid not in matches or len(matches) > 10:
        return []
    return [matches[i] for i in sorted(matches)]


class TelegramAlbums:
    def __init__(self) -> None:
        self._client: TelegramClient | None = None
        self._lock = asyncio.Lock()
        self._slots = asyncio.Semaphore(3)
        self._retry_at = 0.0
        self._closed = False

    async def _connect(self) -> TelegramClient | None:
        async with self._lock:
            if self._closed or monotonic() < self._retry_at:
                return None
            if self._client and self._client.is_connected():
                return self._client
            if self._client:
                await self._client.disconnect()
                self._client = None
            client = TelegramClient(
                MemorySession(),
                int(API_ID),
                API_HASH,
                receive_updates=False,
                connection_retries=1,
                request_retries=1,
                timeout=5,
                flood_sleep_threshold=0,
            )
            try:
                await client.connect()
                account = await client.sign_in(bot_token=TOKEN_BOT)
                if not account.bot or str(account.id) != TOKEN_BOT.partition(":")[0]:
                    raise ValueError("Unexpected Telegram account")
                if self._closed:
                    await client.disconnect()
                    return None
            except BaseException as exc:
                self._retry_at = monotonic() + 60
                if isinstance(
                    exc, (errors.ApiIdInvalidError, errors.AccessTokenInvalidError, errors.AccessTokenExpiredError)
                ):
                    self._retry_at = float("inf")
                await client.disconnect()
                raise
            self._client = client
            return client

    def _failed(self, exc: Exception, operation: str) -> None:
        if isinstance(exc, errors.FloodWaitError):
            self._retry_at = max(self._retry_at, monotonic() + exc.seconds)
        logger.warning("Telegram album {} failed ({})", operation, type(exc).__name__)

    async def complete(self, source: Message, known: tuple[Message, ...]) -> tuple[MediaSource, ...]:
        if not API_ID or not API_HASH or not source.bot or source.bot.token != TOKEN_BOT:
            return known
        group = source.media_group_id or next((m.media_group_id for m in known if m.media_group_id), None)
        if len(known) >= 10 or not (source.photo or (group and (source.video or source.document))):
            return known
        try:
            async with asyncio.timeout(12), self._slots:
                client = await self._connect()
                if client is None:
                    return known
                cached = {m.message_id: m for m in known}
                batch = await _lookup(client, source, group, set(cached))
            if not batch:
                return known
            # Every cached ID was queried too. Don't restore deleted parts from Redis.
            members: list[MediaSource] = []
            for item in batch:
                if local := cached.get(item.id):
                    # Retain aiogram file_unique_id so queued /chat files are not uploaded twice.
                    members.append(
                        local.model_copy(
                            update={"media_group_id": str(item.grouped_id), "caption": item.message or None}
                        )
                    )
                elif remote := _attachment(item):
                    members.append(remote)
            logger.info(
                "Telegram album resolved: cached={}, matched={}, available={}", len(known), len(batch), len(members)
            )
            return tuple(members)
        except Exception as exc:
            self._failed(exc, f"lookup in {source.chat.type} (using {len(known)} cached)")
            return known

    async def download(self, item: AlbumAttachment, destination: BinaryIO) -> bool:
        if self._closed or not self._client or monotonic() < self._retry_at:
            return False
        try:
            async with asyncio.timeout(25), self._slots:
                await self._client.download_media(item.media, file=destination, thumb=item.thumb)
                return destination.tell() > 0
        except Exception as exc:
            self._failed(exc, "media download")
            return False

    async def close(self) -> None:
        self._closed = True
        try:
            async with asyncio.timeout(5), self._lock:
                if self._client:
                    await self._client.disconnect()
                    self._client = None
        except Exception as exc:
            self._failed(exc, "disconnect")


telegram_albums = TelegramAlbums()
