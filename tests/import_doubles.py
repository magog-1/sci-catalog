from typing import Any

from app.services.imports.client import SourceMimeError, SourceNotFoundError

PDF_CONTENT = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n"


def arxiv_entry(
    external_id: str,
    *,
    title: str = "Научная работа",
    doi: str = "",
    category: str = "cs.CL",
) -> str:
    doi_element = ""
    if doi:
        doi_element = (
            '<arxiv:doi xmlns:arxiv="http://arxiv.org/schemas/atom">'
            f"{doi}</arxiv:doi>"
        )
    return f"""
    <entry>
      <id>https://arxiv.org/abs/{external_id}</id>
      <updated>2024-02-03T00:00:00Z</updated>
      <published>2024-01-02T00:00:00Z</published>
      <title>{title}</title>
      <summary>Описание работы</summary>
      <author><name>Иванов, И. И.</name></author>
      <arxiv:primary_category xmlns:arxiv="http://arxiv.org/schemas/atom"
        term="{category}"/>
      <category term="{category}"/>
      <category term="stat.ML"/>
      <link href="https://arxiv.org/pdf/{external_id}" title="pdf"
        type="application/pdf"/>
      {doi_element}
    </entry>
    """


def arxiv_feed(*entries: str) -> str:
    return (
        '<feed xmlns="http://www.w3.org/2005/Atom">'
        + "".join(entries)
        + "</feed>"
    )


def openalex_work(
    *,
    work_id: str = "https://openalex.org/W123",
    doi: str = "https://doi.org/10.1000/test",
    pdf_url: str | None = None,
    title: str = "OpenAlex article",
) -> dict[str, Any]:
    return {
        "id": work_id,
        "title": title,
        "doi": doi,
        "publication_date": "2024-03-04",
        "language": "en",
        "authorships": [{"author": {"display_name": "Петров П. П."}}],
        "locations": (
            [
                {
                    "pdf_url": pdf_url,
                    "landing_page_url": "https://example.org/article",
                    "source": {"id": "https://openalex.org/S1"},
                }
            ]
            if pdf_url
            else []
        ),
    }


class FakeExternalClient:
    def __init__(self) -> None:
        self.text_responses: dict[str, str | Exception] = {}
        self.json_responses: dict[str, Any] = {}
        self.pdf_responses: dict[str, bytes | Exception] = {}
        self.calls: list[tuple[str, str]] = []

    def get_text(self, url: str, *, params: dict[str, Any] | None = None) -> str:
        self.calls.append(("text", url))
        response = self.text_responses[url]
        if isinstance(response, Exception):
            raise response
        return response

    def get_json(self, url: str, *, params: dict[str, Any] | None = None) -> Any:
        self.calls.append(("json", url))
        if url not in self.json_responses and "/doi:10.48550%2Farxiv." in url:
            raise SourceNotFoundError("Тестовый arXiv DOI не найден.")
        response = self.json_responses[url]
        if isinstance(response, Exception):
            raise response
        return response

    def download_pdf(self, url: str, *, max_bytes: int) -> bytes:
        self.calls.append(("pdf", url))
        response = self.pdf_responses.get(
            url, SourceMimeError("Тестовый PDF не найден.")
        )
        if isinstance(response, Exception):
            raise response
        if len(response) > max_bytes:
            raise ValueError("Тестовый PDF превышает лимит.")
        return response
