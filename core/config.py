import os
from pathlib import Path

from dotenv import load_dotenv

# Загружаем .env только если переменные ещё не определены (для докера)
if not os.getenv("TOKEN_BOT"):
    env_path = Path(__file__).resolve().parent / ".env"
    if env_path.exists():
        load_dotenv(dotenv_path=env_path)

load_dotenv()


def get_required_env(name: str) -> str:
    """Get an environment variable or raise an error if it's not set."""
    value = os.getenv(name)
    if value is None:
        raise ValueError(f"{name} is not set in the environment variables.")
    return value


BACKEND_ROUTE = get_required_env("BACKEND_ROUTE")

BASE_DIR: Path = Path(__file__).resolve().parent.parent
# objopa_ecosystem/
STORAGE_DIR: Path = BASE_DIR / "storage"
STORAGE_DIR.mkdir(parents=True, exist_ok=True)
UPLOAD_DIR = STORAGE_DIR / "image_generation_uploads"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
UPLOAD_VIDEO_DIR = STORAGE_DIR / "video_generation_uploads"
UPLOAD_VIDEO_DIR.mkdir(parents=True, exist_ok=True)
WORKER_ARCHIVES_DIR = UPLOAD_DIR / "worker_archives"
WORKER_ARCHIVES_DIR.mkdir(parents=True, exist_ok=True)
DOWNLOADS_DIR = BASE_DIR / "downloads"
DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)

TOKEN_BOT = get_required_env("TOKEN_BOT")
API_ID = os.getenv("API_ID", "").strip()
API_HASH = os.getenv("API_HASH", "").strip()
OBZHORA_CHAT_ID = get_required_env("OBZHORA_CHAT_ID")  # Используется в личных целях
ZA_IDEU_CHAT_ID = get_required_env("ZA_IDEU_CHAT_ID")  # Используется в личных целях
MAIN_ACC = int(get_required_env("MAIN_ACC"))  # Используется для проверки запуска бота
COOKIES_ALLOW_USERS_ID = [int(i) for i in get_required_env("COOKIES_ALLOW_USERS_ID").split(",")]
MEXC_JSON_FILE = STORAGE_DIR / "mexc_activities.json"

GIFS_ID = {
    "Салам дай брад": "CgACAgIAAxkBAAMLZ14AAaOekJCeA-Nct3-QfFBf2YTsAAKjPgACMqoRShjIMCPEyv2zNgQ",
    "Бойкот работе": "CgACAgIAAxkBAAMJZ14AAZPMu0dPrqoC2yWaZIb1NiAUAAKyRgACHU9oS5MtGXV2LB3RNgQ",
    "не жили богато": "CgACAgIAAxkBAAMHZ14AAZGCJ9GnF7dvbGyiAcqAcNL6AALoQQACRF4ISnGgBsDr4eyeNgQ",
}


def bounded_env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        raise ValueError(f"{name} must be an integer.") from None
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}.")
    return value


AI_PROVIDER = os.getenv("AI_PROVIDER", "gemini").strip().lower()
if AI_PROVIDER not in {"openai", "gemini"}:
    raise ValueError("AI_PROVIDER must be openai or gemini.")

OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "")
CHATGPT_API_KEY = os.getenv("CHATGPT_API_KEY", "")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "").strip() or CHATGPT_API_KEY.strip()
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-6.2-sol")
OPENAI_REASONING_EFFORT = os.getenv("OPENAI_REASONING_EFFORT", "medium")
OPENAI_VERBOSITY = os.getenv("OPENAI_VERBOSITY", "high").strip().lower()
if OPENAI_VERBOSITY not in {"low", "medium", "high"}:
    raise ValueError("OPENAI_VERBOSITY must be low, medium, or high.")
OPENAI_WEB_SEARCH_ENABLED = os.getenv("OPENAI_WEB_SEARCH_ENABLED", "true").strip().lower() in {"true", "1", "yes", "on"}
OPENAI_TRANSCRIPTION_MODEL = os.getenv("OPENAI_TRANSCRIPTION_MODEL", "gpt-transcribe")
OPENAI_MAX_OUTPUT_TOKENS = bounded_env_int("OPENAI_MAX_OUTPUT_TOKENS", 32768, 16, 32768)
OPENAI_MAX_TOOL_CALLS = bounded_env_int("OPENAI_MAX_TOOL_CALLS", 12, 1, 20)
OPENAI_VIDEO_MAX_FRAMES = bounded_env_int("OPENAI_VIDEO_MAX_FRAMES", 24, 1, 48)
OPENAI_VIDEO_FRAME_INTERVAL = bounded_env_int("OPENAI_VIDEO_FRAME_INTERVAL", 2, 1, 60)
OPENAI_VIDEO_FRAME_MAX_WIDTH = bounded_env_int("OPENAI_VIDEO_FRAME_MAX_WIDTH", 1280, 64, 1920)
OPENAI_VIDEO_MAX_DURATION = bounded_env_int("OPENAI_VIDEO_MAX_DURATION", 600, 1, 1800)
OPENAI_AUDIO_MAX_DURATION = bounded_env_int("OPENAI_AUDIO_MAX_DURATION", 1800, 1, 1800)
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
GEMINI_URL_CONTEXT_ENABLED = os.getenv("GEMINI_URL_CONTEXT_ENABLED", "true").strip().lower() in {
    "true",
    "1",
    "yes",
    "on",
}
SERPER_API_KEY = os.getenv("SERPER_API_KEY", "")
WOLFRAMALPHA_TOKEN = get_required_env("WOLFRAMALPHA_TOKEN")
ALPHAVANTAGE_API_KEY = get_required_env("ALPHAVANTAGE_API_KEY")
COINMARKETCAP_API_KEY = get_required_env("COINMARKETCAP_API_KEY")
TWITTER_COOKIES_TOKEN = get_required_env("TWITTER_COOKIES_TOKEN")
INSTAGRAM_USERNAME = get_required_env("INSTAGRAM_USERNAME")
INSTAGRAM_PASSWORD = os.getenv("INSTAGRAM_PASSWORD", "")

REDIS_HOST = os.getenv("REDIS_HOST", "redis")
REDIS_PORT = int(os.getenv("REDIS_PORT", 6379))
REDIS_PASSWORD = get_required_env("REDIS_PASSWORD")

PASTEBIN_API_KEY = get_required_env("PASTEBIN_API_KEY")
REDIS_SSL = bool(os.getenv("REDIS_SSL", False))
