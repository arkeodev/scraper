from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.embeddings import DeterministicFakeEmbedding
from langchain_core.language_models import FakeListChatModel
from pydantic import Field
from scrapegraphai.telemetry.telemetry import is_telemetry_enabled

from main import format_chat_message
from scraper import app
from scraper.config import tasks
from scraper.graphs.graph_factory import GraphFactory
from scraper.models import create_models
from scraper.scrapers import PdfScraper
from scraper.scrapers.robots import RobotsTxtChecker
from scraper.utils import is_valid_url

PDF_SOURCE = next(task for task in tasks if task.content_source == "pdf")
DOCUMENTS = ["Moles are small mammals.", "They live underground."]
ANSWER = (
    '{"question": "q", "source": "url", '
    '"answers": [{"text": "low", "relevance": 0.1}, {"text": "best", "relevance": 0.9}]}'
)


@pytest.mark.parametrize(
    ("task_id", "prompt", "reply", "expected"),
    [
        (0, ["What is it?"], ANSWER, "best"),
        (1, [], "A summary", "A summary"),
        (2, [], "Key points", "Key points"),
    ],
)
@pytest.mark.parametrize("documents", [DOCUMENTS[:1], DOCUMENTS])
def test_each_task_returns_the_model_output(
    task_id, prompt, reply, expected, documents
):
    graph = GraphFactory.create_graph(
        task_id=task_id,
        documents=documents,
        llm=FakeListChatModel(responses=[reply]),
        embed_model=ConstantEmbedding(size=8),
        content_source="url",
    )

    assert graph.execute(*prompt) == expected


class RecordingChatModel(FakeListChatModel):
    """A fake chat model that keeps the prompts it receives."""

    prompts: list[str] = Field(default_factory=list)

    def _call(self, messages, *args, **kwargs) -> str:
        self.prompts.append(messages[0].content)
        return super()._call(messages, *args, **kwargs)


def test_summary_is_refined_with_each_further_chunk():
    llm = RecordingChatModel(responses=["Draft summary", "Final summary"])
    graph = GraphFactory.create_graph(
        task_id=1, documents=DOCUMENTS, llm=llm, content_source="url"
    )

    assert graph.execute() == "Final summary"
    first_prompt, refine_prompt = llm.prompts
    assert DOCUMENTS[0] in first_prompt
    assert "Draft summary" in refine_prompt
    assert DOCUMENTS[1] in refine_prompt


class ConstantEmbedding(DeterministicFakeEmbedding):
    """Embeds every query like the first document so retrieval always matches."""

    def embed_query(self, text: str) -> list[float]:
        return super().embed_query("Moles are small mammals.")


def test_openai_model_uses_the_ui_settings():
    config = {
        "model_name": "gpt-4o-mini",
        "api_key": "test-key",
        "max_tokens": 50,
        "temperature": 0.2,
    }

    llm = create_models("OpenAI", config).llm

    assert (llm.model_name, llm.max_tokens, llm.temperature) == ("gpt-4o-mini", 50, 0.2)


def test_upload_uses_a_private_file_that_is_deleted(monkeypatch):
    seen = {}

    def fake_get_scraper(task_id, source):
        path = Path(source)
        seen.update(path=path, content=path.read_bytes())
        return SimpleNamespace(scrape=lambda: ["text"])

    monkeypatch.setattr(app, "get_scraper", fake_get_scraper)
    upload = SimpleNamespace(name="../../evil.pdf", getvalue=lambda: b"data")

    assert app.scrape_uploaded_file(PDF_SOURCE, upload) == ["text"]
    assert seen["content"] == b"data"
    assert seen["path"].name == "upload.pdf"
    assert not seen["path"].parent.exists()


def test_pdf_text_is_extracted(tmp_path):
    path = tmp_path / "sample.pdf"
    path.write_bytes(_pdf_with_text("Hello mole"))

    assert "Hello mole" in PdfScraper(str(path)).scrape()[0]


def _pdf_with_text(text: str) -> bytes:
    stream = f"BT /F1 24 Tf 72 700 Td ({text}) Tj ET".encode()
    objects = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 4 0 R"
        b"/Resources<</Font<</F1 5 0 R>>>>>>",
        b"<</Length %d>>stream\n%s\nendstream" % (len(stream), stream),
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
    ]
    data, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, 1):
        offsets.append(len(data))
        data += b"%d 0 obj%s\nendobj\n" % (number, body)
    start = len(data)
    data += b"xref\n0 6\n0000000000 65535 f \n"
    data += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    return data + b"trailer<</Size 6/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % start


def test_chat_content_is_rendered_as_plain_text():
    html = format_chat_message(
        "assistant", "<img src=x onerror=alert(1)>\n\n![x](https://evil.test/?d=1)"
    )

    assert "<img" not in html
    assert "\n" not in html
    assert html.startswith("<div class='chat-message-assistant'>")


@pytest.mark.parametrize(
    ("url", "valid"),
    [
        ("https://example.com/page", True),
        ("http://example.com", True),
        ("file://localhost/etc/passwd", False),
        ("ftp://example.com", False),
        ("javascript:alert(1)", False),
        ("https://", False),
    ],
)
def test_only_http_urls_are_valid(url, valid):
    assert is_valid_url(url) is valid


def test_robots_request_has_a_timeout():
    calls = []

    class Requester:
        def get(self, url, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(text="", raise_for_status=lambda: None)

        def close(self):
            pass

    RobotsTxtChecker("https://example.com/page", Requester()).fetch()

    assert calls[0]["timeout"] > 0


def test_scraping_library_telemetry_is_disabled():
    assert not is_telemetry_enabled()
