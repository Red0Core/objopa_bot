"""Convert Markdown once and send Telegram text and entities together."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TypedDict

from aiogram.types import Message, MessageEntity
from telegramify_markdown import MessageEntity as MarkdownEntity
from telegramify_markdown import convert, split_entities, utf16_len

from core.logger import logger

MESSAGE_LIMIT = 4096
CAPTION_LIMIT = 1024


class MessageTextArgs(TypedDict):
    text: str
    entities: list[MessageEntity] | None
    parse_mode: None


class CaptionArgs(TypedDict):
    caption: str
    caption_entities: list[MessageEntity] | None
    parse_mode: None


@dataclass(slots=True)
class TelegramText:
    text: str
    entities: list[MarkdownEntity] = field(default_factory=list)

    def message_args(self) -> MessageTextArgs:
        return {
            "text": self.text,
            "entities": self._aiogram_entities(),
            "parse_mode": None,
        }

    def caption_args(self) -> CaptionArgs:
        return {
            "caption": self.text,
            "caption_entities": self._aiogram_entities(),
            "parse_mode": None,
        }

    def _aiogram_entities(self) -> list[MessageEntity] | None:
        return [MessageEntity.model_validate(entity.to_dict()) for entity in self.entities] or None


def split_text(
    content: TelegramText, *, first_limit: int = MESSAGE_LIMIT, rest_limit: int = MESSAGE_LIMIT
) -> list[TelegramText]:
    text, entities = content.text, content.entities
    first_chunks = split_entities(text, entities, max_utf16_len=first_limit)
    if first_limit == rest_limit or len(first_chunks) <= 1:
        return [TelegramText(*chunk) for chunk in first_chunks]

    first_text, first_entities = first_chunks[0]
    # The first returned chunk contains the first non-whitespace character.
    cut = len(text) - len(text.lstrip()) + len(first_text.lstrip())
    offset = utf16_len(text[:cut])
    remaining = []
    for entity in entities:
        end = entity.offset + entity.length
        if end > offset:
            start = max(entity.offset, offset)
            remaining.append(entity.copy_with(offset=start - offset, length=end - start))
    rest = split_entities(text[cut:], remaining, max_utf16_len=rest_limit)
    return [TelegramText(first_text, first_entities), *(TelegramText(*chunk) for chunk in rest)]


def markdown_chunks(markdown: str, *, latex_escape: bool = True) -> list[TelegramText]:
    try:
        content = TelegramText(*convert(markdown, latex_escape=latex_escape))
    except Exception as error:
        logger.warning("Telegram Markdown conversion failed: {}", type(error).__name__)
        content = TelegramText(markdown)
    return split_text(content)


async def send_markdown(send: Callable[..., Awaitable[Message]], markdown: str) -> None:
    for chunk in markdown_chunks(markdown):
        await send(**chunk.message_args())


async def edit_markdown(message: Message, markdown: str) -> None:
    chunks = markdown_chunks(markdown)
    if not chunks:
        return
    await message.edit_text(**chunks[0].message_args())
    for chunk in chunks[1:]:
        await message.reply(**chunk.message_args())
