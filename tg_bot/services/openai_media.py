"""Bounded local preparation of audio and video for OpenAI."""

import asyncio
import hashlib
import json
import math
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core import config
from core.logger import logger
from tg_bot.services.gpt import AIModelError

MAX_TELEGRAM_FILE_BYTES = 20_000_000
MAX_TRANSCRIPTION_BYTES = 25_000_000
_FRAME_BYTES = 400_000
_DEMUXERS = "aac,avi,asf,flac,flv,matroska,webm,mov,mp4,m4a,3gp,3g2,mj2,mp3,mpeg,mpegts,ogg,wav"
_MEDIA_SLOTS = asyncio.Semaphore(2)
DIRECT_AUDIO = {".mp3", ".ogg", ".wav", ".flac", ".m4a", ".webm", ".mpga"}
AUDIO_EXTENSIONS = DIRECT_AUDIO | {".aac", ".opus", ".mp4a"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".webm", ".mkv", ".avi", ".mpeg", ".mpg", ".flv", ".wmv", ".3gp", ".m4v"}


@dataclass(frozen=True)
class MediaInfo:
    duration: float
    has_audio: bool
    width: int = 0
    height: int = 0
    video_index: int = -1


@dataclass
class PreparedMedia:
    info: MediaInfo
    frames: list[tuple[float, bytes]]
    audio: Path | None


async def _run(*command: str, timeout: int = 35) -> bytes:
    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError, NotImplementedError:
        raise AIModelError("Для обработки медиа нужны FFmpeg и FFprobe.") from None
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout)
    except (TimeoutError, asyncio.CancelledError) as exc:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        await process.communicate()
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise AIModelError("Превышено время обработки медиа.") from None
    if process.returncode:
        raise AIModelError("FFmpeg/FFprobe не смог обработать медиафайл.")
    return stdout


async def probe(path: Path) -> MediaInfo:
    output = await _run(
        os.getenv("FFPROBE_BIN", "ffprobe"),
        "-v",
        "error",
        "-protocol_whitelist",
        "file",
        "-format_whitelist",
        _DEMUXERS,
        "-probesize",
        "5000000",
        "-analyzeduration",
        "5000000",
        "-show_entries",
        "format=duration:stream=index,codec_type,width,height:stream_disposition=attached_pic",
        "-of",
        "json",
        str(path),
    )
    try:
        data = json.loads(output)
        duration = float(data["format"]["duration"])
        streams = data["streams"]
        video: dict[str, Any] = next(
            (
                stream
                for stream in streams
                if stream["codec_type"] == "video" and not stream.get("disposition", {}).get("attached_pic")
            ),
            {},
        )
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError
        return MediaInfo(
            duration,
            any(stream["codec_type"] == "audio" for stream in streams),
            int(video.get("width", 0)),
            int(video.get("height", 0)),
            int(video.get("index", -1)),
        )
    except KeyError, ValueError, TypeError:
        raise AIModelError("Не удалось определить длительность или дорожки медиафайла.") from None


def sample_times(duration: float) -> list[float]:
    count = min(config.OPENAI_VIDEO_MAX_FRAMES, math.ceil(duration / config.OPENAI_VIDEO_FRAME_INTERVAL))
    return [(index + 0.5) * duration / count for index in range(count)]


async def _ffmpeg(path: Path, *output_args: str, input_args: tuple[str, ...] = ()) -> None:
    command = (
        (sys.executable, str(Path(__file__).resolve().parents[2] / "core" / "ffmpeg_cap.py"))
        if sys.platform.startswith("linux")
        else (os.getenv("FFMPEG_BIN", "ffmpeg"),)
    )
    await _run(
        *command,
        "-nostdin",
        "-v",
        "error",
        "-threads",
        "1",
        "-filter_threads",
        "1",
        "-protocol_whitelist",
        "file",
        "-format_whitelist",
        _DEMUXERS,
        "-max_alloc",
        "33554432",
        *input_args,
        "-i",
        str(path),
        *output_args,
    )


async def prepare_media(path: Path, suffix: str, *, video: bool, directory: Path) -> PreparedMedia:
    async with _MEDIA_SLOTS:
        try:
            async with asyncio.timeout(150):
                return await _prepare_media(path, suffix, video=video, directory=directory)
        except TimeoutError:
            raise AIModelError("Превышено общее время обработки медиа.") from None


async def _prepare_media(path: Path, suffix: str, *, video: bool, directory: Path) -> PreparedMedia:
    info = await probe(path)
    if suffix == ".webm":
        video = info.video_index >= 0
    limit = config.OPENAI_VIDEO_MAX_DURATION if video else config.OPENAI_AUDIO_MAX_DURATION
    if info.duration > limit:
        raise AIModelError(f"Длительность файла превышает лимит {limit} секунд.")
    frames = []
    if video:
        if not (0 < info.width * info.height <= 4096 * 2160) or info.video_index < 0:
            raise AIModelError("Видеодорожка отсутствует или разрешение превышает лимит обработки.")
        seen = set()
        frame = directory / "frame.jpg"
        width = config.OPENAI_VIDEO_FRAME_MAX_WIDTH
        for second in sample_times(info.duration):
            await _ffmpeg(
                path,
                "-map",
                f"0:{info.video_index}",
                "-frames:v",
                "1",
                "-an",
                "-sn",
                "-dn",
                "-vf",
                f"scale='min({width},iw)':'min({width},ih)':force_original_aspect_ratio=decrease",
                "-c:v",
                "mjpeg",
                "-threads",
                "1",
                "-q:v",
                "5",
                "-fs",
                str(_FRAME_BYTES),
                "-y",
                str(frame),
                input_args=("-ss", f"{second:.3f}"),
            )
            if not frame.exists():
                continue
            if 0 < frame.stat().st_size <= _FRAME_BYTES:
                data = frame.read_bytes()
                digest = hashlib.sha256(data).digest()
                if digest not in seen:
                    seen.add(digest)
                    frames.append((second, data))
            frame.unlink()
        if not frames:
            raise AIModelError("Не удалось извлечь кадры из видео.")
    elif not info.has_audio:
        raise AIModelError("В файле нет аудиодорожки.")

    audio = None
    if info.has_audio:
        if not video and suffix in DIRECT_AUDIO:
            audio = path
        else:
            audio = directory / "speech.mp3"
            await _ffmpeg(
                path,
                "-map",
                "0:a:0",
                "-vn",
                "-sn",
                "-dn",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-c:a",
                "libmp3lame",
                "-b:a",
                "48k",
                "-fs",
                str(MAX_TRANSCRIPTION_BYTES),
                "-y",
                str(audio),
            )
        if not audio.exists() or not 0 < audio.stat().st_size < MAX_TRANSCRIPTION_BYTES:
            raise AIModelError("Аудиодорожка пуста или превышает лимит 25 МБ.")
    logger.info(
        "OpenAI media prepared: duration_s={:.1f}, frames={}, has_audio={}", info.duration, len(frames), info.has_audio
    )
    return PreparedMedia(info, frames, audio)
