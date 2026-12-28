"""Recover a public photo album only from Telegram's verified forwarding metadata."""

import io
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from aiogram.types import MessageOriginChannel
from curl_cffi import CurlOpt
from curl_cffi.curl import DEFAULT_CACERT
from curl_cffi.requests import AsyncSession

from tg_bot.services.openai_media import MAX_TELEGRAM_FILE_BYTES

_PHOTO_URL = re.compile(r"https://cdn[0-9]+\.(?:telesco\.pe|telegram-cdn\.org)/file/[a-zA-Z0-9_.-]+")


def public_session() -> AsyncSession:
    # libcurl on Windows can fail to open a CA bundle under a non-ASCII project path.
    options: dict[CurlOpt, int | str] = {CurlOpt.MAXFILESIZE: MAX_TELEGRAM_FILE_BYTES}
    bundle = Path(DEFAULT_CACERT)
    if sys.platform == "win32" and not str(bundle).isascii() and bundle.is_relative_to(Path.cwd()):
        options[CurlOpt.CAINFO] = options[CurlOpt.PROXY_CAINFO] = str(bundle.relative_to(Path.cwd()))
    return AsyncSession(timeout=10, discard_cookies=True, curl_options=options)


async def _read(session: AsyncSession, url: str, dest: BinaryIO, mime: str, limit: int) -> bool:
    async with session.stream("GET", url, allow_redirects=False) as response:
        if response.status_code != 200 or response.headers.get("content-type", "").split(";")[0].lower() != mime:
            return False
        signature = b""
        async for chunk in response.aiter_content():
            if dest.tell() + len(chunk) > limit:
                return False
            if len(signature) < 3:
                signature += chunk[: 3 - len(signature)]
            dest.write(chunk)
        return dest.tell() > 3 and (mime != "image/jpeg" or signature == b"\xff\xd8\xff")


@dataclass(frozen=True, slots=True)
class PublicPhoto:
    message_id: int
    url: str

    async def download(self, session: AsyncSession, destination: BinaryIO) -> bool:
        if not _PHOTO_URL.fullmatch(self.url):
            return False
        return await _read(session, self.url, destination, "image/jpeg", MAX_TELEGRAM_FILE_BYTES)


async def fetch_public_album(
    session: AsyncSession, origin: MessageOriginChannel
) -> tuple[str, list[PublicPhoto]] | None:
    username = origin.chat.username
    if not username or not re.fullmatch(r"[a-zA-Z0-9_]{1,32}", username) or origin.message_id <= 0:
        return None
    url = f"https://t.me/{username}/{origin.message_id}?embed=1&mode=tme"
    data = io.BytesIO()
    if not await _read(session, url, data, "text/html", 1024 * 1024):
        return None
    return _parse_album(data.getvalue().decode("utf-8"), origin)


def _parse_album(page: str, origin: MessageOriginChannel) -> tuple[str, list[PublicPhoto]] | None:
    from lxml import html

    # Usernames can change owners. Verify the numeric channel ID as well as the post.
    username = origin.chat.username or ""
    peer = f"c{-origin.chat.id - 10**12}_"
    posts = html.fromstring(page).find_class("tgme_widget_message")
    if len(posts) != 1 or not posts[0].get("data-peer", "").startswith(peer):
        return None
    post = posts[0]
    if post.get("data-post", "").lower() != f"{username}/{origin.message_id}".lower():
        return None
    groups = post.find_class("tgme_widget_message_grouped_wrap")
    if len(groups) != 1:
        return None
    items = groups[0].find_class("grouped_media_wrap")
    if not 2 <= len(items) <= 10:
        return None
    photos: dict[int, PublicPhoto] = {}
    for item in items:
        if "tgme_widget_message_photo_wrap" not in item.classes:
            return None
        link = re.fullmatch(r"https://t\.me/(\w+)/([0-9]+)\?single", item.get("href", ""))
        image = re.search(r"""background-image:\s*url\(['"]?([^'")]+)['"]?\)""", item.get("style", ""))
        if not link or link[1].lower() != username.lower() or not image or not _PHOTO_URL.fullmatch(image[1]):
            return None
        mid = int(link[2])
        photos[mid] = PublicPhoto(mid, image[1])
    if origin.message_id not in photos or len(photos) != len(items):
        return None
    captions = post.find_class("tgme_widget_message_text")
    caption = ""
    if captions:
        for br in captions[0].iter("br"):
            br.tail = "\n" + (br.tail or "")
        for block in captions[0].iter("blockquote"):
            block.text = "\n" + (block.text or "")
            block.tail = "\n" + (block.tail or "")
        caption = captions[0].text_content().strip()
    return caption, [photos[mid] for mid in sorted(photos)]
