"""Assemble incoming Telegram albums for GPT without downloading files in middleware."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from time import monotonic
from typing import Any, override

from aiogram import BaseMiddleware
from aiogram.types import Message, TelegramObject

from tg_bot.services.message_context import remember_album_item

type AlbumKey = tuple[int | None, int, str]
type SenderKey = tuple[int | None, int | None, int | None]


def _sender(message: Message) -> SenderKey:
    return (
        message.message_thread_id,
        message.from_user.id if message.from_user else None,
        message.sender_chat.id if message.sender_chat else None,
    )


def _is_ask(message: Message) -> bool:
    parts = (message.caption or "").split(maxsplit=1)
    return bool(parts) and parts[0].split("@", 1)[0] == "/ask"


@dataclass(slots=True)
class _Album:
    sender: SenderKey
    started: float
    updated: float
    messages: dict[int, Message] = field(default_factory=dict)
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    handled: asyncio.Event = field(default_factory=asyncio.Event)

    def ordered_messages(self) -> tuple[Message, ...]:
        return tuple(self.messages[message_id] for message_id in sorted(self.messages))


class MediaGroupCollector(BaseMiddleware):
    def __init__(
        self, *, quiet_period: float = 0.6, max_wait: float = 2.0, ttl: float = 1200, max_cached: int = 128
    ) -> None:
        self.quiet_period = quiet_period
        self.max_wait = max_wait
        self.ttl = ttl
        self.max_cached = max_cached
        self._albums: dict[AlbumKey, _Album] = {}
        self._starting: dict[AlbumKey, asyncio.Event] = {}
        self._routing: dict[asyncio.Event, Message] = {}

    async def index_album(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        """Observe updates before a command router can consume the caption or delay a photo."""
        if not isinstance(event, Message):
            return await handler(event, data)
        if event.media_group_id:
            save = remember_album_item(event)
        elif (source := event.reply_to_message) and source.media_group_id and source.photo:
            # Replies can reveal members of older albums that predate the cache.
            save = remember_album_item(source.model_copy().as_(event.bot), from_reply=True)
        else:
            return await handler(event, data)
        pending = asyncio.create_task(save)
        routed = asyncio.Event()
        if event.media_group_id:
            self._routing[routed] = event
            data["album_routed"] = routed
        try:
            return await handler(event, data)
        finally:
            self._routing.pop(routed, None)
            routed.set()
            await pending

    @staticmethod
    def _chat_key(message: Message) -> tuple[int | None, int]:
        return message.bot.id if message.bot else None, message.chat.id

    def _prune(self, now: float) -> None:
        finished = [(key, album.updated) for key, album in self._albums.items() if album.handled.is_set()]
        for key, updated in sorted(finished, key=lambda entry: entry[1]):
            if now - updated < self.ttl and len(self._albums) <= self.max_cached:
                break
            del self._albums[key]

    async def members(self, message: Message, *, wait_for_start: bool = False) -> tuple[Message, ...]:
        if not message.media_group_id:
            return (message,)
        self._prune(monotonic())
        key = (*self._chat_key(message), message.media_group_id)
        album = self._albums.get(key)
        if album is None and wait_for_start:
            # The /ask update can reach this router before the first forwarded photo.
            started = self._starting.setdefault(key, asyncio.Event())
            try:
                async with asyncio.timeout(self.max_wait):
                    await started.wait()
            except TimeoutError:
                pass
            finally:
                if self._starting.get(key) is started:
                    del self._starting[key]
            album = self._albums.get(key)
        if album is None:
            return (message,)
        await album.ready.wait()
        # A reply can omit the caption that was present in the original update.
        messages = album.messages.copy()
        original = messages.get(message.message_id)
        if original is None or message.caption:
            messages[message.message_id] = message
        return tuple(messages[message_id] for message_id in sorted(messages))

    async def _wait_for_previous_album(self, message: Message) -> None:
        """A quick follow-up can arrive before an uncaptioned album is queued in /chat."""
        chat_key, sender = self._chat_key(message), _sender(message)
        # An earlier filter may still be running when the question reaches this router.
        waiting = [
            routed
            for routed, item in self._routing.items()
            if not routed.is_set()
            and self._chat_key(item) == chat_key
            and _sender(item) == sender
            and item.message_id < message.message_id
        ]
        if waiting:
            try:
                async with asyncio.timeout(self.max_wait):
                    await asyncio.gather(*(routed.wait() for routed in waiting))
            except TimeoutError:
                pass
        for key, album in tuple(self._albums.items()):
            if (
                key[:2] == chat_key
                and album.sender == sender
                and not album.handled.is_set()
                and min(album.messages) < message.message_id
            ):
                await album.ready.wait()
                if not any((item.caption or "").strip() for item in album.messages.values()):
                    await album.handled.wait()

    @override
    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if not isinstance(event, Message):
            return await handler(event, data)

        if routed := data.pop("album_routed", None):
            routed.set()
        if not event.media_group_id:
            if event.text and not event.text.startswith("/"):
                await self._wait_for_previous_album(event)
            return await handler(event, data)

        now = monotonic()
        self._prune(now)
        key = (*self._chat_key(event), event.media_group_id)
        if album := self._albums.get(key):
            if event.message_id in album.messages:
                return None
            album.messages[event.message_id] = event
            album.updated = now
            if not album.ready.is_set():
                return None

            # The first handler already has its own snapshot. Route late updates separately.
            if _is_ask(event):
                return await handler(event, {**data, "media_album": album.ordered_messages()})
            return await handler(event, data)

        album = _Album(_sender(event), now, now, {event.message_id: event})
        self._albums[key] = album
        if started := self._starting.pop(key, None):
            started.set()
        try:
            while len(album.messages) < 10:
                # One item cannot be a complete album. Give the second update the full time budget.
                now = monotonic()
                deadline = album.started + self.max_wait
                quiet_from = now if len(album.messages) == 1 else album.updated
                wait = min(deadline, quiet_from + self.quiet_period) - now
                if wait <= 0:
                    break
                await asyncio.sleep(wait)

            members = album.ordered_messages()
            captioned = [message for message in members if message.caption and message.caption.strip()]
            # Route /ask even when a preceding album item also has a caption.
            command = next((message for message in captioned if _is_ask(message)), None)
            primary = command or (captioned[0] if captioned else members[0])
            album.ready.set()
            return await handler(primary, {**data, "media_album": members})
        finally:
            album.ready.set()
            album.handled.set()
            self._prune(monotonic())
