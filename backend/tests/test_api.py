import sys
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from fpdf import FPDF
from langchain_core.embeddings import Embeddings
from langchain_core.messages import AIMessage

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import main  # noqa: E402


class WordEmbeddings(Embeddings):
    """Counts hashed words, so texts that share words are close."""

    def __init__(self):
        self.seen = []

    def embed_documents(self, texts):
        return [self.embed_query(t) for t in texts]

    def embed_query(self, text):
        self.seen.append(text)
        vector = [0.0] * 64
        for word in text.lower().split():
            vector[sum(word.encode()) % 64] += 1
        return vector


class FakeLLM:
    def __init__(self):
        self.prompts = []

    def invoke(self, messages):
        self.prompts.append("\n".join(m.content for m in messages))
        return AIMessage("general" if "routing classifier" in self.prompts[-1] else "answer")


@pytest.fixture
def llm(monkeypatch):
    fake = FakeLLM()
    monkeypatch.setattr(main, "build_llm", lambda **kwargs: fake)
    return fake


@pytest.fixture
def embedder(monkeypatch):
    fake = WordEmbeddings()
    monkeypatch.setattr(main, "get_embeddings", lambda: fake)
    return fake


@pytest.fixture
def client(llm, embedder):
    main._stores.clear()
    return TestClient(main.app)


def pdf(*pages):
    doc = FPDF()
    doc.set_font("helvetica", size=12)
    for page in pages:
        doc.add_page()
        doc.multi_cell(0, 10, page)
    return bytes(doc.output())


def upload(client, session, *pages):
    return client.post(
        "/upload",
        files={"file": ("a.pdf", pdf(*pages), "application/pdf")},
        data={"session_id": session},
    )


def ask(client, session, message):
    return client.post("/chat", json={"message": message, "session_id": session})


def test_answer_cites_the_right_page(client, llm):
    session = str(uuid.uuid4())
    assert upload(client, session, "Cats sleep all day.", "Refunds take fourteen days.").status_code == 200
    body = ask(client, session, "How many days do refunds take?").json()
    assert body["route"] == "pdf"
    assert body["sources"][0] == {
        "text": "Refunds take fourteen days.",
        "page": 2,
        "source": "a.pdf",
    }
    assert "Refunds take fourteen days." in llm.prompts[-1]


def test_another_session_cannot_reach_the_pdf(client, llm):
    upload(client, str(uuid.uuid4()), "The secret code is 4471.")
    body = ask(client, str(uuid.uuid4()), "What is the secret code in the document?").json()
    assert body["route"] == "general"
    assert body["sources"] == []
    assert body["inspector"]["indexed_pdf"] is False
    assert "4471" not in "".join(llm.prompts)


@pytest.mark.parametrize("session", ["", "short", "x" * 65])
def test_bad_session_id_is_rejected(client, session):
    assert ask(client, session, "hi").status_code == 422
    assert upload(client, session, "text").status_code == 422


def test_oldest_session_is_dropped_at_the_limit(client, monkeypatch):
    monkeypatch.setattr(main, "MAX_SESSIONS", 2)
    sessions = [str(uuid.uuid4()) for _ in range(3)]
    for session in sessions:
        upload(client, session, "text")
    assert list(main._stores) == sessions[1:]


def test_e5_prefixes_are_used_but_not_shown(client, embedder, monkeypatch):
    monkeypatch.setenv("EMBEDDING_MODEL_NAME", "intfloat/multilingual-e5-small")
    session = str(uuid.uuid4())
    upload(client, session, "Refunds take fourteen days.")
    body = ask(client, session, "When do refunds arrive from the document?").json()
    assert embedder.seen[0].startswith("passage: ")
    assert embedder.seen[-1].startswith("query: ")
    assert body["sources"][0]["text"] == "Refunds take fourteen days."


def test_non_pdf_is_rejected(client):
    response = client.post(
        "/upload",
        files={"file": ("a.txt", b"x", "text/plain")},
        data={"session_id": str(uuid.uuid4())},
    )
    assert response.status_code == 400


def test_arabic_spelling_variants_are_unified():
    assert main.normalize_text("إِجازةٌ") == main.normalize_text("اجازه")


@pytest.mark.parametrize(
    "question", ["لخص الوثيقة", "في أي صفحة ذكر ذلك؟", "Summarise the file", "What is in this PDF?"]
)
def test_document_questions_are_recognised(question):
    assert main.explicitly_mentions_document(question)


@pytest.mark.parametrize("question", ["How do I improve my profile?", "What are natural resources?"])
def test_hints_match_whole_words_only(question):
    assert not main.explicitly_mentions_document(question)


def test_damaged_pdf_is_reported(client):
    response = client.post(
        "/upload",
        files={"file": ("a.pdf", b"not a pdf", "application/pdf")},
        data={"session_id": str(uuid.uuid4())},
    )
    assert response.status_code == 422
    assert "Could not read" in response.json()["detail"]


def test_large_pdf_is_rejected(client, monkeypatch):
    monkeypatch.setattr(main, "MAX_UPLOAD_MB", 0)
    assert upload(client, str(uuid.uuid4()), "text").status_code == 413


@pytest.mark.parametrize("path", ["/chat", "/chat/stream"])
def test_provider_errors_are_not_shown(client, monkeypatch, path):
    def fail(**kwargs):
        raise RuntimeError("org_secret_123 rate limited")

    monkeypatch.setattr(main, "build_llm", fail)
    response = client.post(path, json={"message": "hi", "session_id": str(uuid.uuid4())})
    assert response.status_code == 502
    assert "org_secret" not in response.text


def test_missing_key_keeps_its_own_status(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    client = TestClient(main.app)
    response = client.post("/chat", json={"message": "hi", "session_id": str(uuid.uuid4())})
    assert response.status_code == 503
