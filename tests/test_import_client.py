import httpx
import pytest

from app.config import ImportSettings
from app.services.imports.arxiv import parse_arxiv_feed
from app.services.imports.client import (
    ExternalHttpClient,
    SourceFileTooLargeError,
    SourceHttpError,
    SourceNetworkError,
    SourceResponseError,
)
from tests.import_doubles import PDF_CONTENT, arxiv_entry, arxiv_feed


def settings(**changes: object) -> ImportSettings:
    values = {
        "max_attempts": 3,
        "retry_delay_seconds": 0,
        "request_delay_seconds": 0,
        **changes,
    }
    return ImportSettings(**values)


def test_arxiv_atom_parsing_and_partial_damage() -> None:
    feed = parse_arxiv_feed(
        arxiv_feed(
            arxiv_entry("2401.01234v2", doi="10.1000/test", title="  A   title "),
            "<entry><id>https://arxiv.org/abs/broken</id></entry>",
        )
    )

    assert len(feed.works) == 1
    assert len(feed.errors) == 1
    work = feed.works[0]
    assert work.base_id == "2401.01234"
    assert work.version == 2
    assert work.title == "A title"
    assert work.authors == ["Иванов, И. И."]
    assert work.categories == ["cs.CL", "stat.ML"]
    assert work.doi == "10.1000/test"
    assert work.content_date.isoformat() == "2024-02-03"


def test_empty_and_malformed_arxiv_feed() -> None:
    assert parse_arxiv_feed(arxiv_feed()).works == []
    with pytest.raises(SourceResponseError):
        parse_arxiv_feed("<feed>")


def test_retries_timeout_429_and_5xx_without_network() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ReadTimeout("timeout", request=request)
        if attempts == 2:
            return httpx.Response(429, request=request)
        return httpx.Response(200, text="ok", request=request)

    with ExternalHttpClient(
        settings(), transport=httpx.MockTransport(handler), sleeper=lambda _: None
    ) as client:
        assert client.get_text("https://example.org/api") == "ok"
    assert attempts == 3


def test_permanent_http_error_is_not_retried() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(400, request=request)

    with ExternalHttpClient(
        settings(), transport=httpx.MockTransport(handler), sleeper=lambda _: None
    ) as client:
        with pytest.raises(SourceHttpError):
            client.get_text("https://example.org/api")
    assert attempts == 1


def test_temporary_failure_is_limited() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(503, request=request)

    with ExternalHttpClient(
        settings(max_attempts=2),
        transport=httpx.MockTransport(handler),
        sleeper=lambda _: None,
    ) as client:
        with pytest.raises(SourceNetworkError):
            client.get_text("https://example.org/api")
    assert attempts == 2


def test_streaming_file_limit_and_pdf_validation() -> None:
    def large_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-length": "100", "content-type": "application/pdf"},
            content=PDF_CONTENT,
            request=request,
        )

    with ExternalHttpClient(
        settings(), transport=httpx.MockTransport(large_handler), sleeper=lambda _: None
    ) as client:
        with pytest.raises(SourceFileTooLargeError):
            client.download_pdf("https://example.org/file.pdf", max_bytes=20)
        with pytest.raises(SourceResponseError):
            client.download_pdf("file:///etc/passwd", max_bytes=20)
