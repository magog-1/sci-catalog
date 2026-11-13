from dataclasses import dataclass
from datetime import date
from urllib.parse import quote

from app.services.catalog import normalize_doi
from app.services.imports.arxiv import split_arxiv_id
from app.services.imports.client import (
    ExternalHttpClient,
    SourceNotFoundError,
    SourceResponseError,
    validate_external_url,
)

OPENALEX_API_URL = "https://api.openalex.org/works"


class OpenAlexMatchError(ValueError):
    pass


@dataclass(frozen=True)
class OpenAlexLocation:
    pdf_url: str
    landing_page_url: str | None
    location_id: str | None


@dataclass(frozen=True)
class OpenAlexWork:
    work_id: str
    title: str | None
    doi: str | None
    publication_date: date | None
    language: str | None
    authors: list[str]
    pdf_location: OpenAlexLocation | None


def parse_openalex_date(value: object) -> date | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise SourceResponseError("OpenAlex вернул некорректную дату публикации.")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        message = "OpenAlex вернул некорректную дату публикации."
        raise SourceResponseError(message) from exc


def parse_location(value: object) -> OpenAlexLocation | None:
    if not isinstance(value, dict):
        return None
    pdf_url = value.get("pdf_url")
    if not isinstance(pdf_url, str) or not pdf_url:
        return None
    try:
        validate_external_url(pdf_url)
    except SourceResponseError:
        return None
    landing_page_url = value.get("landing_page_url")
    if not isinstance(landing_page_url, str) or not landing_page_url:
        landing_page_url = None
    else:
        try:
            validate_external_url(landing_page_url)
        except SourceResponseError:
            landing_page_url = None
    source = value.get("source")
    source_id = source.get("id") if isinstance(source, dict) else None
    if not isinstance(source_id, str):
        source_id = None
    return OpenAlexLocation(
        pdf_url=pdf_url,
        landing_page_url=landing_page_url,
        location_id=source_id,
    )


def parse_openalex_work(value: object) -> OpenAlexWork:
    if not isinstance(value, dict):
        raise SourceResponseError("OpenAlex вернул некорректное описание работы.")
    work_id = value.get("id")
    if not isinstance(work_id, str) or not 1 <= len(work_id) <= 255:
        raise SourceResponseError("OpenAlex вернул некорректный идентификатор работы.")
    title = value.get("title")
    if title is not None and not isinstance(title, str):
        raise SourceResponseError("OpenAlex вернул некорректное название.")
    if title and len(title) > 500:
        raise SourceResponseError("Название OpenAlex превышает допустимую длину.")
    raw_doi = value.get("doi")
    doi = normalize_doi(raw_doi) if isinstance(raw_doi, str) else None
    if doi is not None and len(doi) > 255:
        raise SourceResponseError("DOI из OpenAlex превышает допустимую длину.")
    language = value.get("language")
    if language is not None and (
        not isinstance(language, str) or len(language) > 20
    ):
        raise SourceResponseError("OpenAlex вернул некорректный язык.")
    authors = []
    authorships = value.get("authorships", [])
    if isinstance(authorships, list):
        for authorship in authorships:
            if not isinstance(authorship, dict):
                continue
            author = authorship.get("author")
            name = author.get("display_name") if isinstance(author, dict) else None
            if isinstance(name, str) and name.strip():
                authors.append(name.strip())
    locations = value.get("locations", [])
    pdf_location = None
    if isinstance(locations, list):
        for location in locations:
            pdf_location = parse_location(location)
            if pdf_location is not None:
                break
    return OpenAlexWork(
        work_id=work_id,
        title=title.strip() if isinstance(title, str) else None,
        doi=doi,
        publication_date=parse_openalex_date(value.get("publication_date")),
        language=language,
        authors=authors,
        pdf_location=pdf_location,
    )


def find_openalex_work(
    http_client: ExternalHttpClient,
    *,
    doi: str | None,
    arxiv_external_id: str,
    mailto: str,
) -> OpenAlexWork:
    params = {"mailto": mailto} if mailto else None
    if doi:
        normalized_doi = normalize_doi(doi)
        try:
            response = http_client.get_json(
                f"{OPENALEX_API_URL}/doi:{quote(normalized_doi or '', safe='')}",
                params=params,
            )
        except SourceNotFoundError as exc:
            raise OpenAlexMatchError("Совпадение по DOI не найдено.") from exc
        return parse_openalex_work(response)

    base_id, _ = split_arxiv_id(arxiv_external_id)
    arxiv_doi = f"10.48550/arxiv.{base_id.lower()}"
    try:
        response = http_client.get_json(
            f"{OPENALEX_API_URL}/doi:{quote(arxiv_doi, safe='')}",
            params=params,
        )
    except SourceNotFoundError:
        pass
    else:
        return parse_openalex_work(response)

    params = {
        "filter": f"locations.landing_page_url:https://arxiv.org/abs/{base_id}",
        "per-page": 2,
        **({"mailto": mailto} if mailto else {}),
    }
    response = http_client.get_json(OPENALEX_API_URL, params=params)
    if not isinstance(response, dict) or not isinstance(response.get("results"), list):
        raise SourceResponseError("OpenAlex вернул некорректный список работ.")
    results = response["results"]
    if len(results) != 1:
        reason = "не найдено" if not results else "неоднозначно"
        raise OpenAlexMatchError(f"Совпадение по arXiv ID {reason}.")
    return parse_openalex_work(results[0])
