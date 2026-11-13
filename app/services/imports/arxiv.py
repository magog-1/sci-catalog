import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import date, datetime
from urllib.parse import urlparse

from app.services.imports.client import SourceResponseError, validate_external_url

ATOM_NS = "http://www.w3.org/2005/Atom"
ARXIV_NS = "http://arxiv.org/schemas/atom"
ARXIV_ID_RE = re.compile(
    r"^(?P<base>[A-Za-z0-9][A-Za-z0-9./-]{0,199}?)v(?P<version>[1-9][0-9]*)$"
)


@dataclass(frozen=True)
class ArxivWork:
    base_id: str
    version: int
    title: str
    description: str | None
    authors: list[str]
    content_date: date | None
    categories: list[str]
    primary_category: str
    doi: str | None
    source_url: str
    pdf_url: str

    @property
    def external_id(self) -> str:
        return f"{self.base_id}v{self.version}"


@dataclass(frozen=True)
class ArxivFeed:
    works: list[ArxivWork]
    errors: list[str] = field(default_factory=list)


def split_arxiv_id(value: str) -> tuple[str, int]:
    match = ARXIV_ID_RE.fullmatch(value.strip())
    if match is None:
        raise SourceResponseError("Ответ arXiv содержит некорректный идентификатор.")
    return match.group("base"), int(match.group("version"))


def clean_text(value: str | None) -> str:
    return " ".join((value or "").split())


def parse_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
    except ValueError as exc:
        raise SourceResponseError("Ответ arXiv содержит некорректную дату.") from exc


def parse_entry(entry: ET.Element) -> ArxivWork:
    source_url = clean_text(entry.findtext(f"{{{ATOM_NS}}}id"))
    validate_external_url(source_url)
    parsed_url = urlparse(source_url)
    if not parsed_url.path.startswith("/abs/"):
        raise SourceResponseError("Ответ arXiv не содержит ссылки на работу.")
    base_id, version = split_arxiv_id(parsed_url.path.removeprefix("/abs/"))
    title = clean_text(entry.findtext(f"{{{ATOM_NS}}}title"))
    if not 1 <= len(title) <= 500:
        raise SourceResponseError("Ответ arXiv содержит некорректное название.")
    authors = [
        clean_text(author.findtext(f"{{{ATOM_NS}}}name"))
        for author in entry.findall(f"{{{ATOM_NS}}}author")
    ]
    authors = [author for author in authors if author]
    categories = [
        category.strip()
        for element in entry.findall(f"{{{ATOM_NS}}}category")
        if (category := element.get("term", "").strip())
    ]
    primary_element = entry.find(f"{{{ARXIV_NS}}}primary_category")
    primary_category = (
        primary_element.get("term", "").strip()
        if primary_element is not None
        else ""
    )
    if not primary_category and categories:
        primary_category = categories[0]
    if not primary_category:
        raise SourceResponseError("Ответ arXiv не содержит основную категорию.")
    published = parse_date(entry.findtext(f"{{{ATOM_NS}}}published"))
    updated = parse_date(entry.findtext(f"{{{ATOM_NS}}}updated"))
    pdf_url = ""
    for link in entry.findall(f"{{{ATOM_NS}}}link"):
        if link.get("title") == "pdf":
            pdf_url = link.get("href", "")
            break
    if not pdf_url:
        pdf_url = f"https://arxiv.org/pdf/{base_id}v{version}"
    validate_external_url(pdf_url)
    doi = clean_text(entry.findtext(f"{{{ARXIV_NS}}}doi")) or None
    return ArxivWork(
        base_id=base_id,
        version=version,
        title=title,
        description=clean_text(entry.findtext(f"{{{ATOM_NS}}}summary")) or None,
        authors=authors,
        content_date=updated or published,
        categories=categories or [primary_category],
        primary_category=primary_category,
        doi=doi,
        source_url=source_url,
        pdf_url=pdf_url,
    )


def parse_arxiv_feed(content: str) -> ArxivFeed:
    try:
        root = ET.fromstring(content)
    except ET.ParseError as exc:
        raise SourceResponseError("Не удалось разобрать Atom-ответ arXiv.") from exc
    if root.tag != f"{{{ATOM_NS}}}feed":
        raise SourceResponseError("arXiv вернул неподдерживаемый формат ответа.")
    works = []
    errors = []
    for entry in root.findall(f"{{{ATOM_NS}}}entry"):
        try:
            works.append(parse_entry(entry))
        except SourceResponseError as exc:
            errors.append(str(exc))
    return ArxivFeed(works=works, errors=errors)
