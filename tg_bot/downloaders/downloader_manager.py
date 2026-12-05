"""
Менеджер скачивания медиа с приоритетами и улучшенной обработкой ошибок.
Приоритет: кастомные версии -> yt-dlp -> gallery-dl
"""

from __future__ import annotations

import asyncio
import re
import traceback
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, List, Optional

from core.config import DOWNLOADS_DIR
from core.logger import logger
from core.memory import DOWNLOAD_SLOT, cleanup_paths, trim_memory
from tg_bot.utils.cookies_manager import cookies_manager

from .patterns import INSTAGRAM_REGEX, TWITTER_REGEX

if TYPE_CHECKING:
    from tg_bot.utils.telegram_text import TelegramText

    from .spotify import TrackInfo


class DownloaderType(Enum):
    CUSTOM = "custom"
    YTDLP = "yt-dlp"
    YTDLP_COOKIES = "yt-dlp_cookies"
    GALLERY_DL = "gallery-dl"
    SPOTIFY = "spotify"
    TWITTER = "twitter"
    INSTAGRAM = "instagram"
    INSTAGRAM_WEB = "instagram_web_parser"
    INSTAGRAM_NATIVE = "instagram_native"
    INSTALOADER = "instaloader"


@dataclass
class DownloadResult:
    """Результат скачивания медиа."""

    success: bool
    files: List[Path]
    caption: Optional[str | TelegramText] = None
    error: Optional[str] = None
    downloader_used: Optional[DownloaderType] = None
    spotify_tracks: list["TrackInfo"] | None = None


class DownloaderManager:
    """Менеджер для управления различными способами скачивания."""

    def __init__(self):
        self.download_attempts = []

    async def download_media(self, url: str) -> DownloadResult:
        return await self._download_media_impl(url, use_cookies=False)

    async def download_media_with_cookies(self, url: str) -> DownloadResult:
        return await self._download_media_impl(url, use_cookies=True)

    async def _download_media_impl(self, url: str, use_cookies: bool = False) -> DownloadResult:
        async with DOWNLOAD_SLOT:
            try:
                return await self._download_media_unlocked(url, use_cookies=use_cookies)
            finally:
                self.download_attempts = self.download_attempts[-12:]
                trim_memory()

    async def _download_media_unlocked(self, url: str, use_cookies: bool = False) -> DownloadResult:
        from .spotify import SPOTIFY_ALBUM_REGEX, SPOTIFY_TRACK_REGEX

        self.download_attempts = []

        is_instagram = bool(INSTAGRAM_REGEX.search(url))
        is_custom_platform = is_instagram or TWITTER_REGEX.match(url)
        instagram_use_cookies = use_cookies or (
            bool(is_instagram) and await cookies_manager.has_pooled_cookies("instagram")
        )
        effective_use_cookies = instagram_use_cookies if is_instagram else use_cookies

        if is_instagram:
            # Native API first when configured; preserve the existing Web API intact.
            # Never retry HTTP 429 through Web: that would evade the rate limit.
            try:
                from .instagram_native import (
                    NativeInstagramError,
                    NativeRateLimited,
                    download_instagram_native_media,
                    get_native_bearer,
                    mark_native_rate_limited,
                )

                bearer = await get_native_bearer()
                if bearer:
                    # Respect the Web downloader's global Instagram cooldown too.
                    from core.redis_client import get_redis

                    try:
                        redis = await get_redis()
                        if await redis.exists("instagram:global:cooldown"):
                            return DownloadResult(
                                success=False,
                                files=[],
                                caption=None,
                                error="Instagram: временное ограничение запросов (cooldown).",
                                downloader_used=None,
                            )
                    except Exception:
                        pass  # Existing Web downloader will check Redis again.
                    try:
                        prefix = await download_instagram_native_media(url, bearer)
                        native_result = self._collect_instagram_download(
                            shortcode=prefix,
                            downloader_used=DownloaderType.INSTAGRAM_NATIVE,
                            attempt_label="Instagram native API",
                        )
                        if native_result.success:
                            return native_result
                    except NativeRateLimited:
                        await mark_native_rate_limited()
                        return DownloadResult(
                            success=False,
                            files=[],
                            caption=None,
                            error="Instagram: HTTP 429 — запросы временно приостановлены.",
                            downloader_used=None,
                        )
                    except NativeInstagramError as exc:
                        # Exception messages are deliberately sanitized, never contain Bearer.
                        logger.info("Instagram native API unavailable: {}", type(exc).__name__)
            except Exception as exc:
                # A native adapter failure cannot disable the working Web path.
                logger.warning("Instagram native adapter failed: {}", type(exc).__name__)
            return await self._try_instagram_web_parser(url, use_cookies=effective_use_cookies)

        if track_match := SPOTIFY_TRACK_REGEX.fullmatch(url):
            return await self._try_spotify(track_match.group(1), is_album=False)
        if album_match := SPOTIFY_ALBUM_REGEX.fullmatch(url):
            return await self._try_spotify(album_match.group(1), is_album=True)

        custom_result = await self._try_custom_downloaders(url, use_cookies=effective_use_cookies)
        if custom_result.success:
            return custom_result

        if is_custom_platform:
            logger.warning(f"Custom platform failed for {url}, not trying other methods - {custom_result}")
            return custom_result

        ytdlp_result = await self._try_ytdlp(url, use_cookies=use_cookies)
        if ytdlp_result.success:
            return ytdlp_result

        gallery_result = await self._try_gallery_dl(url, use_cookies=use_cookies)
        if gallery_result.success:
            return gallery_result

        attempts_summary = "\n".join(self.download_attempts)
        error_message = f"❌ Все попытки скачивания неудачны:\n{attempts_summary}"

        return DownloadResult(success=False, files=[], caption=None, error=error_message, downloader_used=None)

    async def _try_custom_downloaders(self, url: str, use_cookies: bool = False) -> DownloadResult:
        try:
            if TWITTER_REGEX.match(url):
                from .twitter import download_twitter_media

                logger.info(f"Attempting Twitter download for: {url}")
                img_files, vid_files, caption, error = await download_twitter_media(url)

                if (img_files or vid_files) and not error:
                    all_files = (img_files or []) + (vid_files or [])
                    self.download_attempts.append("Twitter: Success")

                    return DownloadResult(
                        success=True,
                        files=all_files,
                        caption=caption,
                        error=None,
                        downloader_used=DownloaderType.TWITTER,
                    )

                if caption and not error:
                    self.download_attempts.append("Twitter: Text-only tweet")

                    return DownloadResult(
                        success=True,
                        files=[],
                        caption=caption,
                        error=None,
                        downloader_used=DownloaderType.TWITTER,
                    )

                self.download_attempts.append(f"Twitter: {error or 'No media found'}")

        except Exception as e:
            logger.error(f"Custom downloader error: {e}\n{traceback.format_exc()}")
            self.download_attempts.append(f"Custom: Exception - {self._clean_error_text(str(e))}")

        return DownloadResult(
            success=False,
            files=[],
            caption=None,
            error="\n".join(self.download_attempts),
            downloader_used=None,
        )

    async def _try_spotify(self, spotify_id: str, *, is_album: bool) -> DownloadResult:
        from .spotify import download_spotify_album, download_spotify_track
        from .spotify_audio import prepare_spotify_audio

        tracks: list[TrackInfo] = []
        try:
            if is_album:
                caption, tracks = await asyncio.to_thread(download_spotify_album, spotify_id)
            else:
                track = await asyncio.to_thread(download_spotify_track, spotify_id)
                tracks = [track]
                caption = f"{track.title or spotify_id} - {track.artist or 'Unknown'}"
            await asyncio.to_thread(prepare_spotify_audio, tracks)
        except Exception as exc:
            cleanup_paths([track.local_path for track in tracks])
            cleanup_paths([track.local_cover_path for track in tracks if track.local_cover_path])
            logger.exception("Spotify download failed for {}", spotify_id)
            error = f"Spotify: {self._clean_error_text(str(exc))}"
            self.download_attempts.append(error)
            return DownloadResult(success=False, files=[], error=error, downloader_used=DownloaderType.SPOTIFY)

        files = [track.local_path for track in tracks]
        files.extend(dict.fromkeys(track.local_cover_path for track in tracks if track.local_cover_path))
        self.download_attempts.append("Spotify: Success")
        return DownloadResult(
            success=True, files=files, caption=caption, downloader_used=DownloaderType.SPOTIFY, spotify_tracks=tracks
        )

    async def _try_instagram_web_parser(self, url: str, use_cookies: bool = False) -> DownloadResult:
        web_parser_error = None
        try:
            from .instagram_web_parser import download_instagram_web_media

            logger.info(f"Attempting Instagram web parser download for: {url} (use_cookies={use_cookies})")
            shortcode, error = await download_instagram_web_media(url, use_cookies=use_cookies)
            if shortcode and not error:
                result = self._collect_instagram_download(
                    shortcode=shortcode,
                    downloader_used=DownloaderType.INSTAGRAM_WEB,
                    attempt_label="Instagram web parser",
                )
                if result.success:
                    return result

            web_parser_error = error or "Unknown error"
            self.download_attempts.append(f"Instagram web parser: {web_parser_error}")
        except Exception as e:
            logger.error(f"Instagram web parser error: {e}\n{traceback.format_exc()}")
            web_parser_error = f"Exception - {self._clean_error_text(str(e))}"
            self.download_attempts.append(f"Instagram web parser: {web_parser_error}")

        return DownloadResult(
            success=False,
            files=[],
            caption=None,
            error=web_parser_error or "instagram web parser failed",
            downloader_used=None,
        )

    async def _try_instaloader(self, url: str) -> DownloadResult:
        try:
            from .instagram import download_instagram_media as download_instagram_with_instaloader

            logger.info(f"Attempting Instaloader fallback for: {url}")
            shortcode, error = await download_instagram_with_instaloader(url)
            if shortcode and not error:
                result = self._collect_instagram_download(
                    shortcode=shortcode,
                    downloader_used=DownloaderType.INSTALOADER,
                    attempt_label="Instaloader",
                )
                if result.success:
                    return result

            self.download_attempts.append(f"Instaloader: {error or 'Unknown error'}")
        except Exception as e:
            logger.error(f"Instaloader fallback error: {e}\n{traceback.format_exc()}")
            self.download_attempts.append(f"Instaloader: Exception - {self._clean_error_text(str(e))}")

        return DownloadResult(success=False, files=[], caption=None, error="instaloader failed")

    def _collect_instagram_download(
        self,
        *,
        shortcode: str,
        downloader_used: DownloaderType,
        attempt_label: str,
    ) -> DownloadResult:
        files = sorted([file_path for file_path in DOWNLOADS_DIR.iterdir() if file_path.name.startswith(shortcode)])
        caption = None
        media_files = []

        for file_path in files:
            if file_path.suffix.lower() == ".txt":
                caption = file_path.read_text(encoding="utf-8")
                if len(caption) > 8000:
                    caption = caption[:8000]
                file_path.unlink(missing_ok=True)
            else:
                media_files.append(file_path)

        self.download_attempts.append(f"{attempt_label}: {'Success' if media_files else 'No media files found'}")

        # instagram-download-source-log-v1
        if media_files and downloader_used == DownloaderType.INSTAGRAM_NATIVE:
            logger.info("Instagram: downloaded via BEARER (native API), files={}", len(media_files))
        elif media_files and downloader_used == DownloaderType.INSTAGRAM_WEB:
            logger.info("Instagram: downloaded via WEB API, files={}", len(media_files))

        return DownloadResult(
            success=bool(media_files),
            files=media_files,
            caption=caption,
            error=None if media_files else f"{attempt_label} did not create media files",
            downloader_used=downloader_used if media_files else None,
        )

    async def _has_saved_cookies(self, site_name: str) -> bool:
        try:
            available_cookies = await cookies_manager.list_available_cookies()
        except Exception as e:
            logger.debug(f"Saved cookies check failed for {site_name}: {e}")
            return False

        return site_name.lower() in available_cookies

    async def _try_ytdlp(self, url: str, use_cookies: bool = False) -> DownloadResult:
        try:
            from .ytdlp import download_with_ytdlp

            logger.info(f"Attempting yt-dlp download for: {url} (use_cookies={use_cookies})")
            files, caption, error = await download_with_ytdlp(url, use_cookies=use_cookies)

            if files:
                video_files = [f for f in files if f.suffix.lower() in (".mp4", ".mov", ".mkv", ".webm")]

                if video_files:
                    self.download_attempts.append("yt-dlp: Success (video)")
                    return DownloadResult(
                        success=True,
                        files=video_files,
                        caption=caption,
                        error=None,
                        downloader_used=DownloaderType.YTDLP_COOKIES
                        if caption and caption.endswith("cookies_used")
                        else DownloaderType.YTDLP,
                    )
                self.download_attempts.append("yt-dlp: No video files found")
            else:
                if error:
                    filtered_error = self._filter_ytdlp_error(error)
                    self.download_attempts.append(f"yt-dlp: {filtered_error}")
                else:
                    self.download_attempts.append("yt-dlp: No files downloaded")

        except Exception as e:
            logger.error(f"yt-dlp error: {e}")
            filtered_error = self._filter_ytdlp_error(str(e))
            self.download_attempts.append(f"yt-dlp: Exception - {filtered_error}")

        return DownloadResult(success=False, files=[], caption=None, error="yt-dlp failed", downloader_used=None)

    def _filter_ytdlp_error(self, error: str) -> str:
        error = self._clean_error_text(error)
        error_lower = error.lower()

        if "not available" in error_lower or "unavailable" in error_lower:
            return "Видео недоступно"
        elif "private" in error_lower or "permission" in error_lower:
            return "Видео приватное или нет доступа"
        elif "age-restricted" in error_lower or "sign in" in error_lower:
            return "Видео с возрастными ограничениями"
        elif "copyright" in error_lower or "removed" in error_lower:
            return "Видео удалено или нарушение авторских прав"
        elif "geo" in error_lower or "region" in error_lower or "country" in error_lower:
            return "Видео заблокировано в вашем регионе"
        elif "network" in error_lower or "timeout" in error_lower or "connection" in error_lower:
            return "Проблемы с сетью или таймаут"
        elif "too large" in error_lower or "file too large" in error_lower:
            return "Файл слишком большой для скачивания"
        elif "unsupported url" in error_lower or "no video formats" in error_lower:
            return "Неподдерживаемый URL или формат"
        elif "extractor" in error_lower:
            return "Ошибка извлечения данных"
        else:
            return error[:100] + "..." if len(error) > 100 else error

    def _instagram_error_message(self, use_cookies: bool) -> str:
        attempts_summary = "\n".join(self.download_attempts)
        attempts_lower = attempts_summary.lower()
        unavailable_markers = (
            "returned an error page",
            "unavailable for the current account",
            "deleted, private, age-restricted",
        )
        auth_markers = (
            "accounts/login",
            "login page",
            "login required",
            "requires login",
            "use --cookies",
            "empty media response",
            "unauthorized",
            "require_login",
        )

        if any(marker in attempts_lower for marker in unavailable_markers):
            return (
                "Instagram: ❌ Пост недоступен для текущего аккаунта/cookies. "
                "Проверь, открывается ли он в браузере под этим же аккаунтом."
            )

        if any(marker in attempts_lower for marker in auth_markers):
            if use_cookies:
                return (
                    "Instagram: ❌ Cookies не сработали или Instagram временно ограничил доступ. "
                    "Обнови cookies через /set_cookies и повтори /d <url>."
                )
            return (
                "Instagram: ❌ Instagram не отдал медиа без авторизации. "
                "Загрузи cookies через /set_cookies и повтори /d <url>."
            )

        return attempts_summary

    def _is_terminal_instagram_error(self, error: str) -> bool:
        error_lower = error.lower()
        terminal_markers = (
            "returned an error page",
            "unavailable for the current account",
            "deleted, private, age-restricted",
            "instagram ограничил доступ",
            "http 429",
            "cooling down",
            "http 403",
        )
        return any(marker in error_lower for marker in terminal_markers)

    async def _try_gallery_dl(self, url: str, use_cookies: bool = False) -> DownloadResult:
        try:
            from .gallery_dl import download_with_gallery_dl

            logger.info(f"Attempting gallery-dl download for: {url} (use_cookies={use_cookies})")
            files, caption, error = await download_with_gallery_dl(url, use_cookies=use_cookies)

            if files:
                self.download_attempts.append("gallery-dl: Success")
                return DownloadResult(
                    success=True,
                    files=files,
                    caption=caption,
                    error=None,
                    downloader_used=DownloaderType.GALLERY_DL,
                )
            if error:
                filtered_error = self._filter_gallery_dl_error(error)
                self.download_attempts.append(f"gallery-dl: {filtered_error}")
            else:
                self.download_attempts.append("gallery-dl: No files downloaded")

        except Exception as e:
            logger.error(f"gallery-dl error: {e}")
            filtered_error = self._filter_gallery_dl_error(str(e))
            self.download_attempts.append(f"gallery-dl: Exception - {filtered_error}")

        return DownloadResult(success=False, files=[], caption=None, error="gallery-dl failed", downloader_used=None)

    def _filter_gallery_dl_error(self, error: str) -> str:
        error = self._clean_error_text(error)
        error_lower = error.lower()

        if "403" in error or "forbidden" in error_lower:
            return "Доступ запрещен (403)"
        elif "404" in error or "not found" in error_lower:
            return "Страница не найдена (404)"
        elif "401" in error or "unauthorized" in error_lower:
            return "Требуется авторизация (401)"
        elif "429" in error or "rate limit" in error_lower or "too many requests" in error_lower:
            return "Превышен лимит запросов (429)"
        elif "500" in error or "internal server error" in error_lower:
            return "Ошибка сервера (500)"
        elif "502" in error or "bad gateway" in error_lower:
            return "Плохой шлюз (502)"
        elif "503" in error or "service unavailable" in error_lower:
            return "Сервис недоступен (503)"
        elif "timeout" in error_lower or "timed out" in error_lower:
            return "Превышено время ожидания"
        elif "connection" in error_lower and ("refused" in error_lower or "failed" in error_lower):
            return "Ошибка подключения"
        elif "ssl" in error_lower or "certificate" in error_lower:
            return "Ошибка SSL сертификата"
        elif "unsupported" in error_lower:
            return "Неподдерживаемый сайт или формат"
        elif "no extractor" in error_lower:
            return "Нет подходящего экстрактора для этого сайта"
        elif "private" in error_lower or "protected" in error_lower:
            return "Приватный или защищенный контент"
        else:
            return error[:100] + "..." if len(error) > 100 else error

    @staticmethod
    def _clean_error_text(error: str) -> str:
        error = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", error)
        return " ".join(error.split())


downloader_manager = DownloaderManager()
