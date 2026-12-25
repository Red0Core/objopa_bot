"""Recover readable Telegram reply context, including rich blocks."""

import asyncio
import json
from collections import deque
from time import monotonic
from typing import Any

from aiogram.types import Message

from core.logger import logger
from core.redis_client import get_redis

TTL = 86400
MAX_BYTES = 131072

# Telegram replies contain only the selected message, even for an album we sent.
_recent_posts: deque[tuple[float, frozenset[str], str]] = deque(maxlen=128)


def _post_prefix(message: Message) -> str:
    sender = message.from_user
    bot_id = message.bot.id if message.bot else (sender.id if sender and sender.is_bot else 0)
    return f"ai:post:{bot_id}:{message.chat.id}:"


def _post_id(message: Message) -> str:
    return f"album:{message.media_group_id}" if message.media_group_id else str(message.message_id)


async def remember_sent_post(messages: list[Message], text: str) -> None:
    """Keep albums separate, even when one download produces several Telegram groups."""
    parts = [item for item in messages if isinstance(item, Message)]
    if len(parts) < 2:
        return
    groups: dict[tuple[str, str], dict[int, Message]] = {}
    for item in parts:
        # A split caption belongs to the first group of this post.
        post_id = _post_id(item) if item.photo else _post_id(parts[0])
        groups.setdefault((_post_prefix(item), post_id), {})[item.message_id] = item

    entries: dict[str, str] = {}
    for (prefix, post_id), members in groups.items():
        photos = [
            (item.message_id, item.media_group_id, item.photo[-1].model_dump(mode="json", exclude_none=True))
            for item in sorted(members.values(), key=lambda msg: msg.message_id)
            if item.photo
        ]
        payload = json.dumps({"text": text, "photos": photos}, ensure_ascii=False)
        if len(payload.encode("utf-8")) > MAX_BYTES:
            continue
        key = prefix + post_id
        aliases = {prefix + str(message_id) for message_id in members} - {key}
        _recent_posts.append((monotonic() + TTL, frozenset({key, *aliases}), payload))
        entries[key] = payload
        entries.update(dict.fromkeys(aliases, post_id))
    if not entries:
        return
    try:
        async with asyncio.timeout(1):
            redis = await get_redis()
            async with redis.pipeline() as pipe:
                for key, value in entries.items():
                    pipe.set(key, value, ex=TTL)
                await pipe.execute()
    except Exception:
        logger.warning("Sent post saved in memory only")


async def sent_post_context(source: Message) -> tuple[tuple[Message, ...], str] | None:
    prefix = _post_prefix(source)
    key = prefix + _post_id(source)
    now = monotonic()
    while _recent_posts and _recent_posts[0][0] <= now:
        _recent_posts.popleft()
    payload: str | bytes | None = next((data for _, keys, data in reversed(_recent_posts) if key in keys), None)
    try:
        if payload is None:
            if not source.media_group_id and not (source.from_user and source.from_user.is_bot):
                return None
            async with asyncio.timeout(1):
                redis = await get_redis()
                payload = await redis.get(key)
                if isinstance(payload, bytes):
                    payload = payload.decode()
                if payload and (payload.isdecimal() or payload.startswith("album:")):
                    payload = await redis.get(prefix + payload)
        if not payload:
            return None
        post = json.loads(payload)
        photos = tuple(
            Message(message_id=message_id, chat=source.chat, date=source.date, media_group_id=group_id, photo=[photo])
            for message_id, group_id, photo in post["photos"]
        )
        return photos, post["text"]
    except Exception:
        logger.warning("Sent post context unavailable")
        return None


def render(value: Any, *, display_math: bool = False) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(render(item) for item in value)
    if hasattr(value, "model_dump"):
        value = value.model_dump(exclude_none=True)
    if not isinstance(value, dict):
        return ""
    kind = value.get("type", "")
    text = render(value.get("text", ""))
    blocks = "\n\n".join(render(block, display_math=True) for block in value.get("blocks", []))
    if kind == "mathematical_expression":
        delimiter = "$$" if display_math else "$"
        return f"{delimiter}{value['expression']}{delimiter}"
    if kind == "url":
        return f"[{text}]({value['url']})"
    if kind == "heading":
        return "#" * min(6, max(1, value.get("size", 1))) + " " + text
    if kind == "pre":
        return f"```{value.get('language', '')}\n{text}\n```"
    if kind == "list":
        return "\n".join(f"{item.get('label') or '-'} {render(item)}" for item in value.get("items", []))
    if kind == "table":
        rows = ["| " + " | ".join(render(cell) for cell in row) + " |" for row in value.get("cells", [])]
        return "\n".join(rows)
    if kind in {"blockquote", "expandable_blockquote", "pullquote"}:
        return "\n".join("> " + line for line in blocks.splitlines())
    return text or blocks or render(value.get("caption", ""))


def extract_message_text(message: Message) -> str:
    if message.text:
        return message.text
    if message.caption:
        return message.caption
    return render(message.rich_message) if message.rich_message else ""


async def remember_response(message: Message, text: str) -> None:
    if not isinstance(message, Message) or len(text.encode("utf-8")) > MAX_BYTES:
        return
    try:
        async with asyncio.timeout(1):
            redis = await get_redis()
            await redis.set(f"ai:reply:{message.chat.id}:{message.message_id}", text, ex=TTL)
    except Exception:
        logger.warning("Reply context cache unavailable")


async def extract_reply_context(message: Message) -> str:
    if message.quote and message.quote.text:
        return message.quote.text
    source = message.reply_to_message
    if not source:
        return ""
    text = extract_message_text(source)
    if text:
        return text
    try:
        async with asyncio.timeout(1):
            redis = await get_redis()
            text = await redis.get(f"ai:reply:{source.chat.id}:{source.message_id}")
            return text if isinstance(text, str) else ""
    except Exception:
        logger.warning("Reply context cache unavailable")
        return ""
