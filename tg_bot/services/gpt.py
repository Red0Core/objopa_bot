import asyncio
import mimetypes
import time
from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.config import SERPER_API_KEY
from core.logger import logger

# AI SDKs and tools are expensive. Import them only when a request creates a model.
# Router imports and shared exception classes must stay cheap.
if TYPE_CHECKING:
    import httpx
    from google import genai
    from google.genai import types
    from google.genai.chats import AsyncChat

    from tg_bot.services import gemini_tools
    from tg_bot.services.web_search import WebSearchService

    WEB_SEARCH: WebSearchService


def _load_gemini_runtime() -> None:
    global httpx, genai, types, gemini_tools, WEB_SEARCH
    if "genai" in globals():
        return
    import httpx as _httpx
    from google import genai as _genai
    from google.genai import types as _types

    from tg_bot.services import gemini_tools as _gemini_tools
    from tg_bot.services.web_search import WebSearchService

    search = WebSearchService(SERPER_API_KEY)
    httpx = _httpx
    types = _types
    gemini_tools = _gemini_tools
    WEB_SEARCH = search
    genai = _genai  # Assignment last: marks the runtime fully initialized.


# Исключения
class AIModelError(Exception):
    """Базовый класс для ошибок модели ИИ."""

    pass


class APIKeyError(AIModelError):
    """Ошибка неверного или отсутствующего API-ключа."""

    pass


class QuotaExceededError(AIModelError):
    """Ошибка превышения квоты API."""

    pass


class RateLimitError(AIModelError):
    """Ошибка превышения лимита запросов."""

    pass


class UnexpectedResponseError(AIModelError):
    """Ошибка при неожиданном ответе от API."""

    pass


class ModelOverloadedError(AIModelError):
    """Ошибка перегрузки модели."""

    pass


# Интерфейсы
class AIModelInterface(ABC):
    """Интерфейс для моделей ИИ."""

    @abstractmethod
    async def get_response(self, prompt: str, system_prompt: str = "") -> str:
        """Получить ответ от модели ИИ."""
        pass


class AIChatInterface(ABC):
    """Интерфейс для чат-моделей ИИ."""

    @abstractmethod
    def new_chat(self, system_prompt: str = "") -> None:
        """Создать новый чат."""
        pass

    @abstractmethod
    async def send_message(self, prompt: str) -> str:
        """Отправить сообщение в чат."""
        pass


# Реализации моделей
class BaseOpenAIModel(AIModelInterface):
    """Базовый класс для моделей на основе OpenAI API."""

    def __init__(self, api_key: str, model: str, base_url: str):
        if not api_key:
            raise APIKeyError("API ключ не может быть пустым")

        self.api_key = api_key
        self.model = model
        self.base_url = base_url

        import openai

        self.client = openai.AsyncOpenAI(base_url=base_url, api_key=api_key)

    def _prepare_messages(self, prompt: str, system_prompt: str = "") -> list:
        """Подготавливает сообщения для API."""
        messages = [{"role": "user", "content": prompt}]
        if system_prompt:
            messages.insert(0, {"role": "system", "content": system_prompt})
        return messages

    async def get_response(self, prompt: str, system_prompt: str = "") -> str:
        """Получает ответ от модели."""
        if not prompt.strip():
            return ""

        messages = self._prepare_messages(prompt, system_prompt)

        try:
            completion = await self.client.chat.completions.create(model=self.model, messages=messages)

            if not completion.choices:
                logger.warning("Получен пустой ответ от модели")
                return ""

            choice = completion.choices[0]

            # Логируем причину завершения
            if choice.finish_reason == "length":
                logger.warning("Ответ был обрезан из-за лимита токенов")
            elif choice.finish_reason == "stop":
                logger.debug("Ответ завершён корректно")

            content = choice.message.content or ""
            logger.debug(f"Получен ответ от {self.base_url}: {len(content)} символов")

            return content

        except Exception as e:
            import openai

            if isinstance(e, openai.AuthenticationError):
                raise APIKeyError(f"Ошибка аутентификации для {self.base_url}") from e
            if isinstance(e, openai.RateLimitError):
                raise RateLimitError(f"Превышен лимит запросов к {self.base_url}") from e
            if isinstance(e, openai.APIConnectionError):
                raise AIModelError(f"Ошибка подключения к {self.base_url}: {e}") from e
            if isinstance(e, openai.OpenAIError):
                raise UnexpectedResponseError(f"Неожиданная ошибка {self.base_url}: {e}") from e
            raise


class OpenAIModel(BaseOpenAIModel):
    """Модель OpenAI GPT."""

    def __init__(self, api_key: str, model: str = "gpt-4"):
        super().__init__(api_key, model, "https://api.openai.com/v1")

    def _prepare_messages(self, prompt: str, system_prompt: str = "") -> list[dict]:
        """OpenAI использует роль 'system' для системных промптов."""
        messages = [{"role": "user", "content": prompt}]
        if system_prompt:
            messages.insert(0, {"role": "system", "content": system_prompt})
        return messages


class OpenRouterModel(BaseOpenAIModel):
    """Модель через OpenRouter."""

    def __init__(self, api_key: str, model: str = "google/gemini-2.0-flash-exp:free"):
        super().__init__(api_key, model, "https://openrouter.ai/api/v1")


@dataclass
class GeminiFile:
    """Класс для представления файла в Gemini."""

    file_path: Path
    mime_type: str | None = None
    filename: str | None = None
    telegram_id: str | None = None
    media_group_id: str | None = None
    message_id: int | None = None

    def __post_init__(self):
        if not self.file_path.exists():
            raise FileNotFoundError(f"Файл {self.file_path} не найден")

        if self.mime_type is None:
            # Пытаемся угадать MIME-тип на основе расширения файла
            guessed_mime, _ = mimetypes.guess_type(str(self.file_path))
            if guessed_mime:
                self.mime_type = guessed_mime
                logger.debug(f"Guessed MIME type for {self.file_path}: {self.mime_type}")
            else:
                # Специальные случаи для текстовых файлов без стандартных расширений,
                # или если угадать не удалось. Gemini может принимать некоторые text/* MIME-типы.
                if self.file_path.suffix.lower() == ".txt":
                    self.mime_type = "text/plain"
                elif self.file_path.suffix.lower() == ".md":
                    self.mime_type = "text/markdown"
                elif self.file_path.suffix.lower() == ".html":
                    self.mime_type = "text/html"
                elif self.file_path.suffix.lower() == ".xml":
                    self.mime_type = "text/xml"
                else:
                    logger.warning(
                        f"Could not reliably determine MIME type for {self.file_path}. Using 'application/octet-stream'."
                    )
                    self.mime_type = "application/octet-stream"  # Fallback to generic binary


def order_album_files(files: list[GeminiFile]) -> None:
    """Insert recovered album members in Telegram order without moving unrelated queued files."""
    positions: dict[str, list[int]] = {}
    for index, file in enumerate(files):
        if file.media_group_id and file.message_id is not None:
            positions.setdefault(file.media_group_id, []).append(index)
    for indices in positions.values():
        ordered = sorted((files[i] for i in indices), key=lambda file: file.message_id or 0)
        for index, file in zip(indices, ordered, strict=True):
            files[index] = file


def with_reply_file_positions(prompt: str, files: Sequence[GeminiFile], reply_file_ids: frozenset[str]) -> str:
    """Identify a quoted subset by its position in the assembled upload queue."""
    if not reply_file_ids or len(files) < 2:
        return prompt
    positions = [str(i) for i, file in enumerate(files, 1) if file.telegram_id in reply_file_ids]
    if not positions or len(positions) == len(files):
        return prompt
    return f"{prompt}\n\n[Ответ на вложения № {', '.join(positions)} из {len(files)} в текущем сообщении.]"


async def wait_for_file_active(client: Any, file_obj: Any) -> Any:
    """Ожидает, пока файл Gemini перейдет в состояние ACTIVE."""
    start_time = time.time()
    # Максимальное время ожидания для файла (например, 5 минут для больших видео)
    # Можно настроить в зависимости от ожидаемых размеров файлов.
    MAX_WAIT_TIME_SECONDS = 5 * 60
    POLLING_INTERVAL_SECONDS = 5  # Интервал между проверками

    logger.info(f"Ожидание активации файла Gemini: {file_obj.name} (URI: {file_obj.uri})")

    while file_obj.state.name == "PROCESSING":
        if time.time() - start_time > MAX_WAIT_TIME_SECONDS:
            logger.error(f"Время ожидания активации файла {file_obj.name} истекло.")
            raise TimeoutError(f"Файл {file_obj.name} не перешел в ACTIVE состояние за {MAX_WAIT_TIME_SECONDS} секунд.")

        await asyncio.sleep(POLLING_INTERVAL_SECONDS)
        file_obj = await client.aio.files.get(name=file_obj.name)  # Повторно получаем статус файла

    if file_obj.state.name != "ACTIVE":
        logger.error(f"Файл {file_obj.name} перешел в состояние: {file_obj.state.name}, но не ACTIVE.")
        raise ValueError(f"Файл {file_obj.name} не активен. Текущее состояние: {file_obj.state.name}")

    logger.info(f"Файл Gemini {file_obj.name} успешно активирован за {time.time() - start_time:.2f} секунд.")
    return file_obj


class GeminiModel(AIModelInterface):
    """Модель Google Gemini."""

    def __init__(self, api_key: str, model: str = "gemini-3.5-flash-lite"):
        if not api_key:
            raise APIKeyError("API ключ для Gemini не может быть пустым")

        _load_gemini_runtime()
        self.api_key = api_key
        self.model = model
        self.client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                client_args={"trust_env": False},
                async_client_args={"trust_env": False, "transport": httpx.AsyncHTTPTransport(trust_env=False)},
            ),
        )
        self.files_to_upload: list[GeminiFile] = []

    def add_file(self, gemini_file: GeminiFile) -> None:
        """Добавляет файл для использования в запросах к Gemini."""
        self.files_to_upload.append(gemini_file)

    async def get_response(self, prompt: str, system_prompt: str = "") -> str:
        """Получает ответ от Gemini."""
        if not prompt.strip() and not self.files_to_upload:
            return ""
        files, self.files_to_upload = self.files_to_upload, []

        # Список путей к локальным файлам, которые нужно удалить после попытки загрузки в Gemini API
        files_to_delete_locally: list[Path] = []

        try:
            contents: list[types.PartUnionDict] = []
            if prompt.strip():
                contents.append(types.Part.from_text(text=prompt))

            config = gemini_tools.build_gemini_config(self.model, system_prompt)

            if files:
                uploaded_files = []
                for gemini_file in files:
                    try:
                        # Загружаем файл, используя file_path и mime_type из объекта GeminiFile
                        # Передаем mime_type=None, если он 'application/octet-stream', чтобы Gemini сам определил
                        uploaded_file = await self.client.aio.files.upload(
                            file=gemini_file.file_path,
                            config=types.UploadFileConfig(
                                mime_type=gemini_file.mime_type
                                if gemini_file.mime_type != "application/octet-stream"
                                else None
                            ),
                        )
                        # Добавляем загруженный файл в список содержимого
                        uploaded_files.append(uploaded_file)
                        # Добавляем путь в список для удаления ТОЛЬКО после успешной загрузки в Gemini
                        files_to_delete_locally.append(gemini_file.file_path)
                    except Exception as upload_e:
                        if len(files) > 1:
                            raise AIModelError("Gemini не смог загрузить все вложения запроса.") from upload_e
                        logger.error(f"Ошибка загрузки файла {gemini_file.file_path} в Gemini File API: {upload_e}")
                        # Если загрузка не удалась, файл останется локально для возможной отладки
                        continue
                contents.extend(
                    await asyncio.gather(*[wait_for_file_active(self.client, file) for file in uploaded_files])
                )

            chat = self.client.aio.chats.create(model=self.model, config=config)
            return await gemini_tools.run_gemini_turn(chat, contents, WEB_SEARCH, self.model, system_prompt)

        except AIModelError:
            raise
        except Exception as e:
            logger.error(f"Ошибка при запросе к Gemini: {e}")
            if "error" in str(e).lower() and "model is overloaded" in str(e).lower():
                raise ModelOverloadedError("Модель временно перегружена брадок.") from e
            raise UnexpectedResponseError(f"Ошибка Gemini: {e}") from e
        finally:
            # Удаляем локальные временные файлы, которые были успешно загружены в Gemini API
            for local_path in files_to_delete_locally:
                if local_path.exists():
                    local_path.unlink(missing_ok=True)
                    logger.info(
                        f"Deleted temporary local file after successful upload to Gemini File API: {local_path}"
                    )

    def _is_valid_response(self, response) -> bool:
        """Проверяет валидность ответа."""
        return bool(
            response and response.candidates and response.candidates[0].content and response.candidates[0].content.parts
        )

    def _extract_response_text(self, response) -> str:
        """Извлекает текст из ответа."""
        result_parts = []

        for part in response.candidates[0].content.parts:
            if hasattr(part, "function_call") and part.function_call:
                logger.debug(f"Gemini function_call: {part.function_call}")
            elif hasattr(part, "text") and part.text:
                result_parts.append(part.text)

        return "".join(result_parts)


class GeminiChatModel(AIChatInterface):
    """Чат-модель Google Gemini."""

    def __init__(self, api_key: str, model: str = "gemini-3.5-flash-lite"):
        if not api_key:
            raise APIKeyError("API ключ для Gemini Chat не может быть пустым")

        _load_gemini_runtime()
        self.client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                client_args={"trust_env": False},
                async_client_args={"trust_env": False, "transport": httpx.AsyncHTTPTransport(trust_env=False)},
            ),
        )
        self.model = model
        self.chat: AsyncChat | None = None
        self.system_prompt = ""
        self.search_context = gemini_tools.SearchContext()
        self._message_lock = asyncio.Lock()
        self.files_to_upload: list[GeminiFile] = []

    def add_file(self, gemini_file: GeminiFile) -> None:
        """Добавляет файл для использования в следующем сообщении к Gemini Chat."""
        self.add_files((gemini_file,))

    def add_files(self, attachments: Sequence[GeminiFile]) -> None:
        if self.chat is None:
            raise AIModelError("Чат не инициализирован. Вызовите new_chat() сначала.")
        self.files_to_upload.extend(attachments)

    def new_chat(self, system_prompt: str = "") -> None:
        """Создает новый чат."""
        try:
            self.system_prompt = system_prompt
            self.search_context = gemini_tools.SearchContext()
            config = gemini_tools.build_gemini_config(self.model, system_prompt)

            self.chat = self.client.aio.chats.create(model=self.model, config=config)

        except Exception as e:
            logger.error(f"Ошибка создания чата Gemini: {e}")
            raise AIModelError(f"Не удалось создать чат: {e}") from e

    async def send_message(
        self,
        prompt: str,
        *,
        attachment: GeminiFile | None = None,
        attachments: Sequence[GeminiFile] = (),
        reply_file_ids: frozenset[str] = frozenset(),
    ) -> str:
        async with self._message_lock:
            self.add_files((attachment, *attachments) if attachment is not None else attachments)
            order_album_files(self.files_to_upload)
            return await self._send_message(with_reply_file_positions(prompt, self.files_to_upload, reply_file_ids))

    async def _send_message(self, prompt: str) -> str:
        """Отправляет сообщение в чат, включая добавленные файлы."""
        if not self.chat:
            raise AIModelError("Чат не инициализирован. Вызовите new_chat() сначала.")

        files, self.files_to_upload = self.files_to_upload, []
        if not prompt.strip() and not files:
            return ""

        # Список путей к локальным файлам, которые нужно удалить после попытки загрузки в Gemini API
        files_to_delete_locally = [attachment.file_path for attachment in files]

        try:
            from google.genai import types

            message_parts: list[types.PartUnionDict] = []
            if prompt.strip():
                message_parts.append(types.Part.from_text(text=prompt))

            if files:
                uploaded_files = []
                for gemini_file in files:
                    try:
                        # Асинхронно загружаем файл, используя file_path и mime_type из объекта GeminiFile
                        uploaded_file = await self.client.aio.files.upload(
                            file=gemini_file.file_path,
                            config=types.UploadFileConfig(
                                mime_type=gemini_file.mime_type
                                if gemini_file.mime_type != "application/octet-stream"
                                else None
                            ),
                        )
                        uploaded_files.append(uploaded_file)
                    except Exception as upload_e:
                        if len(files) > 1:
                            raise AIModelError("Gemini не смог загрузить все вложения запроса.") from upload_e
                        logger.error(f"Ошибка загрузки файла {gemini_file.file_path} в Gemini File API: {upload_e}")
                        continue

                message_parts.extend(
                    await asyncio.gather(*[wait_for_file_active(self.client, file) for file in uploaded_files])
                )

            return await gemini_tools.run_gemini_turn(
                self.chat, message_parts, WEB_SEARCH, self.model, self.system_prompt, self.search_context
            )

        except AIModelError:
            raise
        except Exception as e:
            logger.error(f"Ошибка отправки сообщения в Gemini чат: {e}")
            if "error" in str(e).lower() and "model is overloaded" in str(e).lower():
                raise ModelOverloadedError("Модель временно перегружена брадок.") from e
            raise UnexpectedResponseError(f"Ошибка чата Gemini: {e}") from e
        finally:
            # Удаляем локальные временные файлы завершённого хода.
            for local_path in files_to_delete_locally:
                if local_path.exists():
                    local_path.unlink(missing_ok=True)
                    logger.info(f"Deleted local Gemini attachment: {local_path}")

    def close(self) -> None:
        self.chat = None
        for attachment in self.files_to_upload:
            attachment.file_path.unlink(missing_ok=True)
        self.files_to_upload.clear()
        closer = getattr(self.client, "close", None)
        if callable(closer):
            try:
                closer()
            except Exception:
                logger.debug("Failed to close Gemini client", exc_info=True)


if TYPE_CHECKING:
    from tg_bot.services.openai_provider import OpenAIResponsesChat, OpenAIResponsesModel


def create_ai_model() -> GeminiModel | OpenAIResponsesModel:
    from core import config

    if config.AI_PROVIDER == "openai":
        from tg_bot.services.openai_provider import OpenAIResponsesModel

        return OpenAIResponsesModel(config.OPENAI_API_KEY, config.OPENAI_MODEL)
    return GeminiModel(config.GEMINI_API_KEY, config.GEMINI_MODEL)


def create_ai_chat() -> GeminiChatModel | OpenAIResponsesChat:
    from core import config

    if config.AI_PROVIDER == "openai":
        from tg_bot.services.openai_provider import OpenAIResponsesChat

        return OpenAIResponsesChat(config.OPENAI_API_KEY, config.OPENAI_MODEL)
    return GeminiChatModel(config.GEMINI_API_KEY, config.GEMINI_MODEL)
