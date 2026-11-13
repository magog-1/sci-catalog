import time
from collections.abc import Callable, Iterator
from typing import Any
from urllib.parse import urlparse

import httpx

from app.config import ImportSettings, get_settings


class ExternalSourceError(Exception):
    pass


class SourceNetworkError(ExternalSourceError):
    pass


class SourceHttpError(ExternalSourceError):
    def __init__(self, status_code: int) -> None:
        super().__init__(f"Внешний сервис вернул HTTP {status_code}.")
        self.status_code = status_code


class SourceNotFoundError(ExternalSourceError):
    pass


class SourceResponseError(ExternalSourceError):
    pass


class SourceFileTooLargeError(ExternalSourceError):
    pass


class SourceMimeError(ExternalSourceError):
    pass


def validate_external_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise SourceResponseError("Внешний источник вернул некорректный URL.")


class ExternalHttpClient:
    def __init__(
        self,
        settings: ImportSettings,
        *,
        transport: httpx.BaseTransport | None = None,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self.settings = settings
        self.sleeper = sleeper
        self.last_request_at: float | None = None
        self.client = httpx.Client(
            headers={"User-Agent": settings.user_agent},
            timeout=httpx.Timeout(
                connect=settings.connect_timeout_seconds,
                read=settings.read_timeout_seconds,
                write=settings.read_timeout_seconds,
                pool=settings.connect_timeout_seconds,
            ),
            transport=transport,
        )

    def close(self) -> None:
        self.client.close()

    def __enter__(self) -> "ExternalHttpClient":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _wait_for_request_slot(self) -> None:
        if self.last_request_at is not None:
            elapsed = time.monotonic() - self.last_request_at
            remaining = self.settings.request_delay_seconds - elapsed
            if remaining > 0:
                self.sleeper(remaining)
        self.last_request_at = time.monotonic()

    @staticmethod
    def _is_retryable(status_code: int) -> bool:
        return status_code == 429 or 500 <= status_code <= 599

    def _check_response(self, response: httpx.Response, attempt: int) -> bool:
        validate_external_url(str(response.url))
        if self._is_retryable(response.status_code):
            if attempt < self.settings.max_attempts:
                self.sleeper(self.settings.retry_delay_seconds)
                return False
            raise SourceNetworkError(
                "Внешний сервис временно недоступен после повторных попыток."
            )
        if response.status_code == 404:
            raise SourceNotFoundError("Работа не найдена во внешнем источнике.")
        if response.status_code >= 400:
            raise SourceHttpError(response.status_code)
        return True

    def _send(self, url: str, params: dict[str, Any] | None) -> httpx.Response:
        validate_external_url(url)
        for attempt in range(1, self.settings.max_attempts + 1):
            self._wait_for_request_slot()
            try:
                response = self.client.get(
                    url, params=params, follow_redirects=True
                )
            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                if attempt == self.settings.max_attempts:
                    raise SourceNetworkError(
                        "Не удалось связаться с внешним сервисом."
                    ) from exc
                self.sleeper(self.settings.retry_delay_seconds)
                continue
            if self._check_response(response, attempt):
                return response
        raise SourceNetworkError("Внешний сервис недоступен.")

    def get_text(self, url: str, *, params: dict[str, Any] | None = None) -> str:
        response = self._send(url, params)
        try:
            return response.text
        except UnicodeDecodeError as exc:
            raise SourceResponseError(
                "Не удалось прочитать ответ внешнего сервиса."
            ) from exc

    def get_json(self, url: str, *, params: dict[str, Any] | None = None) -> Any:
        response = self._send(url, params)
        try:
            return response.json()
        except ValueError as exc:
            raise SourceResponseError(
                "Внешний сервис вернул некорректный JSON."
            ) from exc

    def download_pdf(self, url: str, *, max_bytes: int) -> bytes:
        validate_external_url(url)
        for attempt in range(1, self.settings.max_attempts + 1):
            self._wait_for_request_slot()
            try:
                with self.client.stream(
                    "GET", url, follow_redirects=True
                ) as response:
                    if not self._check_response(response, attempt):
                        continue
                    content_type = response.headers.get("content-type", "").lower()
                    if "text/html" in content_type or "json" in content_type:
                        raise SourceMimeError("Вместо PDF получен ответ другого типа.")
                    content_length = response.headers.get("content-length")
                    if content_length and int(content_length) > max_bytes:
                        raise SourceFileTooLargeError(
                            "PDF превышает допустимый размер файла."
                        )
                    content = bytearray()
                    for chunk in response.iter_bytes():
                        content.extend(chunk)
                        if len(content) > max_bytes:
                            raise SourceFileTooLargeError(
                                "PDF превышает допустимый размер файла."
                            )
                    if not content.startswith(b"%PDF-"):
                        raise SourceMimeError("Загруженное содержимое не является PDF.")
                    return bytes(content)
            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                if attempt == self.settings.max_attempts:
                    raise SourceNetworkError(
                        "Не удалось скачать PDF из внешнего сервиса."
                    ) from exc
                self.sleeper(self.settings.retry_delay_seconds)
        raise SourceNetworkError("Не удалось скачать PDF из внешнего сервиса.")


def get_external_http_client() -> Iterator[ExternalHttpClient]:
    with ExternalHttpClient(get_settings().imports) as client:
        yield client
