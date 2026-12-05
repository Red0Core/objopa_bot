import asyncio

from core.config import DOWNLOADS_DIR
from core.logger import logger
from core.memory import DOWNLOAD_TTL_SEC, trim_memory


def _purge_stale_downloads(max_age_sec: int) -> int:
    import time

    removed = 0
    now = time.time()
    for file in DOWNLOADS_DIR.glob("*"):
        if not file.is_file():
            continue
        try:
            if max_age_sec and (now - file.stat().st_mtime) < max_age_sec:
                continue
            file.unlink()
            removed += 1
        except Exception as e:  # noqa: BLE001
            logger.error(f"Failed to delete {file}: {e}")
    return removed


async def cleanup_downloads(bot):
    removed = _purge_stale_downloads(max_age_sec=0)
    if removed:
        logger.info(f"Cleaned {removed} files from downloads")
    trim_memory()


async def purge_downloads_loop(bot):
    while True:
        await asyncio.sleep(1800)
        removed = _purge_stale_downloads(DOWNLOAD_TTL_SEC)
        if removed:
            logger.info(f"Purged {removed} stale download files older than {DOWNLOAD_TTL_SEC}s")
        trim_memory()
