from collections import OrderedDict
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from typing import Literal, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from langchain_community.document_loaders import PyPDFLoader
from langchain_community.embeddings import HuggingFaceEmbeddings
from langchain_community.vectorstores import FAISS
from langchain_core.prompts import (
    ChatPromptTemplate,
    HumanMessagePromptTemplate,
    SystemMessagePromptTemplate,
)
from langchain_groq import ChatGroq
from langchain_text_splitters import RecursiveCharacterTextSplitter
from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_EMBEDDING_MODEL = "intfloat/multilingual-e5-small"
DEFAULT_GROQ_MODEL = "openai/gpt-oss-120b"
DEFAULT_ALLOWED_ORIGINS = (
    "http://localhost:3000",
    "http://127.0.0.1:3000",
)

load_dotenv(BASE_DIR / ".env")
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("rag_api")


def parse_csv_env(name: str) -> list[str]:
    return [value.strip() for value in os.getenv(name, "").split(",") if value.strip()]


def get_allowed_origins() -> list[str]:
    return parse_csv_env("ALLOWED_ORIGINS") or list(DEFAULT_ALLOWED_ORIGINS)


def get_allowed_origin_regex() -> Optional[str]:
    value = os.getenv("ALLOWED_ORIGIN_REGEX", "").strip()
    return value or None


def is_groq_configured() -> bool:
    return bool(os.getenv("GROQ_API_KEY"))


app = FastAPI(title="RAG API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=get_allowed_origins(),
    allow_origin_regex=get_allowed_origin_regex(),
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)

# ---------------------------------------------------------------------------
# Globals – loaded once at startup to avoid re-initialising on every request
# ---------------------------------------------------------------------------

embeddings: Optional[HuggingFaceEmbeddings] = None

# One index per browser session, so nobody can query another person's PDF.
# The oldest session is dropped once the limit is reached.
MAX_SESSIONS = int(os.getenv("MAX_SESSIONS", "20"))
MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "20"))
ANSWER_FAILED = "The language model could not answer. Please try again."
SESSION_ID_PATTERN = r"^[A-Za-z0-9-]{32,64}$"
_stores: "OrderedDict[str, FAISS]" = OrderedDict()
_stores_lock = threading.Lock()


def save_store(session_id: str, store: FAISS) -> None:
    with _stores_lock:
        _stores[session_id] = store
        _stores.move_to_end(session_id)
        while len(_stores) > MAX_SESSIONS:
            _stores.popitem(last=False)


def get_store(session_id: str) -> Optional[FAISS]:
    with _stores_lock:
        store = _stores.get(session_id)
        if store is not None:
            _stores.move_to_end(session_id)
        return store

# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    session_id: str = Field(pattern=SESSION_ID_PATTERN)
    history: list["ChatTurn"] = Field(default_factory=list, max_length=20)


class ChatTurn(BaseModel):
    role: Literal["user", "assistant"]
    content: str
    route: Optional[Literal["pdf", "general"]] = None


class InspectorResponse(BaseModel):
    indexed_pdf: bool
    retrieval_query: str
    history_turns: int
    candidate_chunks: int
    used_chunks: int
    decision_basis: list[str] = Field(default_factory=list)
    router_decision: Optional[str] = None
    source_documents: list[str] = Field(default_factory=list)
    source_pages: list[int] = Field(default_factory=list)


class ChatResponse(BaseModel):
    answer: str
    sources: list[dict[str, str | int]] = Field(default_factory=list)
    route: Literal["pdf", "general"]
    response_time: float
    inspector: InspectorResponse


class UploadResponse(BaseModel):
    message: str
    filename: str
    chunks: int


# ---------------------------------------------------------------------------
# Prompt
# ---------------------------------------------------------------------------

RAG_SYSTEM_PROMPT = (
    "You are a helpful assistant. Use ONLY the retrieved PDF context below to answer "
    "the user's question.\n"
    "- If the user writes in Arabic, respond entirely in Arabic.\n"
    "- If the user writes in English, respond entirely in English.\n"
    "- Use the conversation history to resolve follow-up questions like page requests, "
    "quotes, or pronouns that refer to an earlier answer.\n"
    "- The retrieved context contains explicit page labels like [Page 35]. When the "
    "answer comes from the document, mention the relevant page number(s) in the final answer.\n"
    "- If the user asks for a quote, citation, page number, or evidence, quote the most "
    "relevant text exactly as it appears in the retrieved context and include page numbers.\n"
    "- If the answer cannot be found in the context, say so honestly in the user's language "
    "and do NOT make up information.\n\n"
    "Conversation history:\n{history}\n\n"
    "Retrieved PDF context:\n{context}"
)

GENERAL_SYSTEM_PROMPT = (
    "You are a helpful assistant.\n"
    "- If the user writes in Arabic, respond entirely in Arabic.\n"
    "- If the user writes in English, respond entirely in English.\n"
    "- Use the conversation history to resolve follow-up questions when possible.\n"
    "- Answer using your general knowledge.\n"
    "- If you are uncertain, say so honestly."
)

ROUTER_SYSTEM_PROMPT = (
    "You are a routing classifier for a RAG assistant.\n"
    "Decide whether the user's question should be answered from the uploaded PDF "
    "or from general knowledge.\n"
    "If there is an uploaded PDF, prefer pdf when the user asks about the document, "
    "RFC contents, section/page numbers, quotations, evidence, or a follow-up question "
    "that refers to a previous PDF-grounded answer.\n"
    "Reply with exactly one word:\n"
    "- pdf: when the question is about the uploaded file, document, PDF, its "
    "summary, contents, sections, or information likely contained in it.\n"
    "- general: when the question is a broad question unrelated to the uploaded PDF."
)

RAG_PROMPT = ChatPromptTemplate.from_messages(
    [
        SystemMessagePromptTemplate.from_template(RAG_SYSTEM_PROMPT),
        HumanMessagePromptTemplate.from_template("{question}"),
    ]
)

GENERAL_PROMPT = ChatPromptTemplate.from_messages(
    [
        SystemMessagePromptTemplate.from_template(GENERAL_SYSTEM_PROMPT),
        HumanMessagePromptTemplate.from_template(
            "Conversation history:\n{history}\n\nQuestion: {question}"
        ),
    ]
)

ROUTER_PROMPT = ChatPromptTemplate.from_messages(
    [
        SystemMessagePromptTemplate.from_template(ROUTER_SYSTEM_PROMPT),
        HumanMessagePromptTemplate.from_template(
            "Conversation history:\n{history}\n\nQuestion: {question}"
        ),
    ]
)

ARABIC_DIACRITICS_PATTERN = re.compile(r"[\u0610-\u061A\u064B-\u065F\u0670\u06D6-\u06ED]")
WHITESPACE_PATTERN = re.compile(r"\s+")
QUERY_TERM_PATTERN = re.compile(r"[A-Za-z0-9./_-]+|[\u0600-\u06FF]+")

def normalize_text(text: str) -> str:
    normalized = ARABIC_DIACRITICS_PATTERN.sub("", text or "")
    normalized = normalized.replace("ـ", "")
    normalized = (
        normalized.replace("أ", "ا")
        .replace("إ", "ا")
        .replace("آ", "ا")
        .replace("ٱ", "ا")
        .replace("ة", "ه")
        .replace("ى", "ي")
        .replace("ؤ", "و")
        .replace("ئ", "ي")
    )
    normalized = WHITESPACE_PATTERN.sub(" ", normalized)
    return normalized.strip()


def normalize_terms(*terms: str) -> tuple[str, ...]:
    """Spell the terms the way normalize_text spells questions, so they can match."""
    return tuple(dict.fromkeys(normalize_text(term).lower() for term in terms))


FOLLOW_UP_REFERENCE_HINTS = normalize_terms(
    "في أي صفحة",
    "اذكر الصفحة",
    "أرقام الصفحات",
    "استشهد",
    "اقتبس",
    "من الكتاب",
    "من المستند",
    "from the book",
    "from the document",
    "from the pdf",
    "which page",
    "what page",
    "cite",
    "citation",
    "quote",
)

DOCUMENT_REFERENCE_HINTS = FOLLOW_UP_REFERENCE_HINTS + normalize_terms(
    "pdf",
    "document",
    "book",
    "file",
    "section",
    "source",
    "sources",
    "page",
    "pages",
    "rfc",
    "المستند",
    "الوثيقة",
    "الملف",
    "الكتاب",
    "صفحة",
    "الصفحة",
    "القسم",
    "المصدر",
    "المصادر",
)

QUERY_STOPWORDS = set(
    normalize_terms(
        *"a an and are from for how in is it of on or the this to what which".split(),
        *"ما ماذا هو هي في من عن على إلى هذا هذه هات اذكر استشهد اقتبس صفحة الصفحة".split(),
    )
)


def mentions_any(text: str, hints: tuple[str, ...]) -> bool:
    """Match whole words, so "file" is not found inside "profile"."""
    normalized = normalize_text(text).lower()
    return any(
        re.search(rf"(?<!\w){re.escape(hint)}(?!\w)", normalized) for hint in hints
    )


def format_history(history: list[ChatTurn], limit: int = 6) -> str:
    recent_turns = [turn for turn in history if turn.content.strip()][-limit:]
    if not recent_turns:
        return "No prior conversation."

    lines = []
    for turn in recent_turns:
        speaker = "User" if turn.role == "user" else "Assistant"
        route_note = f" [{turn.route}]" if turn.role == "assistant" and turn.route else ""
        content = WHITESPACE_PATTERN.sub(" ", turn.content).strip()
        lines.append(f"{speaker}{route_note}: {content[:600]}")

    return "\n".join(lines)


def format_context(documents) -> str:
    if not documents:
        return "No relevant PDF context retrieved."

    return "\n\n".join(
        f"[Page {document.metadata.get('page', 0) + 1} | Source: {os.path.basename(document.metadata.get('source', ''))}]\n{get_document_text(document)}"
        for document in documents
    )


def extract_query_terms(text: str) -> set[str]:
    normalized = normalize_text(text).lower()
    return {
        term
        for term in QUERY_TERM_PATTERN.findall(normalized)
        if len(term) >= 3 and term not in QUERY_STOPWORDS
    }


def last_pdf_assistant_turn(history: list[ChatTurn]) -> Optional[ChatTurn]:
    for turn in reversed(history):
        if turn.role == "assistant" and turn.route == "pdf" and turn.content.strip():
            return turn
    return None


def is_follow_up_reference_question(question: str, history: list[ChatTurn]) -> bool:
    if mentions_any(question, FOLLOW_UP_REFERENCE_HINTS):
        return True

    if not history:
        return False

    recent_pdf_answer = last_pdf_assistant_turn(history)
    if recent_pdf_answer is None:
        return False

    return len(question.split()) <= 6


def build_retrieval_query(question: str, history: list[ChatTurn]) -> str:
    if not history:
        return question

    if not is_follow_up_reference_question(question, history):
        return question

    recent_turns = history[-4:]
    history_lines = []
    for turn in recent_turns:
        speaker = "User" if turn.role == "user" else "Assistant"
        content = WHITESPACE_PATTERN.sub(" ", turn.content).strip()
        history_lines.append(f"{speaker}: {content[:500]}")

    return f"Current question: {question}\nRecent conversation:\n" + "\n".join(history_lines)


def has_retrieval_overlap(question: str, documents) -> bool:
    if not documents:
        return False

    query_terms = extract_query_terms(question)
    if not query_terms:
        return False

    joined_document_text = normalize_text(
        " ".join(get_document_text(document) for document in documents)
    ).lower()
    matches = sum(1 for term in query_terms if term in joined_document_text)

    return matches >= 2 or (len(query_terms) == 1 and matches == 1)


def explicitly_mentions_document(question: str) -> bool:
    return mentions_any(question, DOCUMENT_REFERENCE_HINTS)


def require_groq_api_key() -> str:
    groq_api_key = os.getenv("GROQ_API_KEY")
    if not groq_api_key:
        raise HTTPException(
            status_code=503,
            detail="GROQ_API_KEY is not set. Add it to the environment or .env file.",
        )
    return groq_api_key


def get_groq_model_name() -> str:
    return os.getenv("GROQ_MODEL", DEFAULT_GROQ_MODEL)


def build_llm(*, streaming: bool = False, temperature: float = 0.2) -> ChatGroq:
    return ChatGroq(
        model=get_groq_model_name(),
        api_key=require_groq_api_key(),
        temperature=temperature,
        streaming=streaming,
    )


def get_embedding_model_name() -> str:
    return os.getenv("EMBEDDING_MODEL_NAME", DEFAULT_EMBEDDING_MODEL)


def get_embeddings() -> HuggingFaceEmbeddings:
    global embeddings

    if embeddings is None:
        embedding_model_name = get_embedding_model_name()
        logger.info("Initialising embeddings model: %s", embedding_model_name)
        embeddings = HuggingFaceEmbeddings(
            model_name=embedding_model_name
        )
        logger.info("Embeddings model is ready")

    return embeddings


def add_embedding_prefix(kind: Literal["query", "passage"], text: str) -> str:
    """E5 models are trained with a prefix that tells queries and passages apart."""
    return f"{kind}: {text}" if "e5" in get_embedding_model_name().lower() else text


def get_document_text(document) -> str:
    return document.metadata.get("original_content") or document.page_content


def build_sources(documents) -> list[dict[str, str | int]]:
    return [
        {
            "text": get_document_text(document),
            "page": document.metadata.get("page", 0) + 1,
            "source": os.path.basename(document.metadata.get("source", "")),
        }
        for document in documents
    ]


def build_inspector(
    *,
    indexed_pdf: bool,
    history: list[ChatTurn],
    retrieval_query: str,
    candidate_documents,
    documents,
    decision_basis: list[str],
    router_decision: Optional[str],
) -> InspectorResponse:
    source_documents = sorted(
        {
            os.path.basename(document.metadata.get("source", ""))
            for document in documents
            if os.path.basename(document.metadata.get("source", ""))
        }
    )
    source_pages = sorted(
        {
            document.metadata.get("page", 0) + 1
            for document in documents
            if document.metadata.get("page") is not None
        }
    )

    return InspectorResponse(
        indexed_pdf=indexed_pdf,
        retrieval_query=retrieval_query,
        history_turns=len([turn for turn in history if turn.content.strip()]),
        candidate_chunks=len(candidate_documents),
        used_chunks=len(documents),
        decision_basis=decision_basis,
        router_decision=router_decision,
        source_documents=source_documents,
        source_pages=source_pages,
    )


def route_question(
    question: str, history: list[ChatTurn], candidate_documents, has_pdf: bool
) -> tuple[Literal["pdf", "general"], Optional[str], list[str]]:
    if not has_pdf:
        return "general", None, [
            "No indexed PDF was available, so the assistant answered from general knowledge."
        ]

    if explicitly_mentions_document(question):
        return "pdf", None, [
            "The user explicitly referenced the uploaded PDF, document structure, pages, or citations."
        ]

    if is_follow_up_reference_question(question, history):
        return "pdf", None, [
            "The question looks like a follow-up to a previous PDF-grounded answer."
        ]

    if has_retrieval_overlap(question, candidate_documents):
        return "pdf", None, [
            "Retrieved chunks overlapped strongly with the user's question, so PDF grounding was preferred."
        ]

    router_response = build_llm(temperature=0).invoke(
        ROUTER_PROMPT.format_messages(
            question=question,
            history=format_history(history),
        )
    )
    decision = router_response.content.strip().lower()
    route = "pdf" if decision.startswith("pdf") else "general"
    decision_basis = [
        "The LLM router selected PDF context based on the question and conversation history."
        if route == "pdf"
        else "The LLM router selected general knowledge because the question did not look document-specific."
    ]
    return route, decision, decision_basis


def retrieve_documents(store: Optional[FAISS], question: str):
    if store is None:
        return []
    return store.similarity_search(
        add_embedding_prefix("query", normalize_text(question)), k=5
    )


def prepare_chat(question: str, history: list[ChatTurn], session_id: str):
    store = get_store(session_id)
    history_text = format_history(history)
    retrieval_query = build_retrieval_query(question, history)
    candidate_documents = retrieve_documents(store, retrieval_query)
    route, router_decision, decision_basis = route_question(
        question, history, candidate_documents, has_pdf=store is not None
    )
    documents = candidate_documents if route == "pdf" else []

    if route == "pdf":
        messages = RAG_PROMPT.format_messages(
            context=format_context(documents),
            history=history_text,
            question=question,
        )
    else:
        messages = GENERAL_PROMPT.format_messages(
            history=history_text,
            question=question,
        )

    inspector = build_inspector(
        indexed_pdf=store is not None,
        history=history,
        retrieval_query=retrieval_query,
        candidate_documents=candidate_documents,
        documents=documents,
        decision_basis=decision_basis,
        router_decision=router_decision,
    )

    return route, documents, messages, inspector

# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@app.get("/")
async def root():
    return {
        "name": "RAG API",
        "status": "ok",
        "docs": "/docs",
        "health": "/health",
        "indexed_documents": len(_stores),
        "groq_configured": is_groq_configured(),
        "embedding_model": get_embedding_model_name(),
        "groq_model": get_groq_model_name(),
    }


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "indexed_documents": len(_stores),
        "groq_configured": is_groq_configured(),
        "embedding_model": get_embedding_model_name(),
        "groq_model": get_groq_model_name(),
    }


@app.get("/health/ready")
async def health_ready():
    if not is_groq_configured():
        raise HTTPException(status_code=503, detail="GROQ_API_KEY is not configured.")

    return {
        "status": "ready",
        "indexed_documents": len(_stores),
        "embedding_model": get_embedding_model_name(),
        "groq_model": get_groq_model_name(),
    }


@app.post("/upload", response_model=UploadResponse)
def upload_pdf(
    file: UploadFile = File(...),
    session_id: str = Form(pattern=SESSION_ID_PATTERN),
):
    """
    Accept a PDF, split it into 800-character chunks with 100-character overlap,
    embed each chunk, and store them in the FAISS index of this session.
    """
    started_at = time.perf_counter()
    filename = file.filename or "uploaded.pdf"

    if not filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are supported.")

    content = file.file.read(MAX_UPLOAD_MB * 1024 * 1024 + 1)
    if len(content) > MAX_UPLOAD_MB * 1024 * 1024:
        raise HTTPException(
            status_code=413, detail=f"The PDF is larger than {MAX_UPLOAD_MB} MB."
        )

    logger.info("Starting PDF upload processing for %s", filename)

    # Persist the upload to a temp file so PyPDFLoader can read it from disk
    with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as tmp:
        tmp.write(content)
        tmp_path = tmp.name

    try:
        try:
            documents = PyPDFLoader(tmp_path).load()
        except Exception as exc:
            logger.warning("Could not read %s: %s", filename, exc)
            raise HTTPException(
                status_code=422,
                detail="Could not read this PDF. It may be damaged or password protected.",
            ) from exc
        logger.info("Loaded %s pages from %s", len(documents), filename)

        splitter = RecursiveCharacterTextSplitter(
            chunk_size=800,
            chunk_overlap=100,
            length_function=len,
        )
        chunks = splitter.split_documents(documents)
        logger.info("Split %s into %s chunks", filename, len(chunks))

        if not chunks:
            raise HTTPException(
                status_code=422, detail="Could not extract any text from the PDF."
            )

        for chunk in chunks:
            original_content = chunk.page_content
            chunk.page_content = add_embedding_prefix(
                "passage", normalize_text(original_content) or original_content
            )
            chunk.metadata["original_content"] = original_content
            chunk.metadata["source"] = filename

        logger.info("Building FAISS index for %s", filename)
        save_store(session_id, FAISS.from_documents(chunks, get_embeddings()))
        logger.info(
            "Finished indexing %s in %.2fs",
            filename,
            time.perf_counter() - started_at,
        )
    finally:
        os.unlink(tmp_path)

    return UploadResponse(
        message="PDF uploaded and indexed successfully.",
        filename=filename,
        chunks=len(chunks),
    )


@app.post("/chat", response_model=ChatResponse)
def chat(request: ChatRequest):
    started_at = time.perf_counter()
    try:
        route, documents, messages, inspector = prepare_chat(
            request.message, request.history, request.session_id
        )
        response = build_llm().invoke(messages)
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Could not answer the question")
        raise HTTPException(status_code=502, detail=ANSWER_FAILED) from exc

    return ChatResponse(
        answer=response.content,
        sources=build_sources(documents),
        route=route,
        response_time=round(time.perf_counter() - started_at, 2),
        inspector=inspector,
    )


@app.post("/chat/stream")
def chat_stream(request: ChatRequest):
    started_at = time.perf_counter()

    try:
        route, documents, messages, inspector = prepare_chat(
            request.message, request.history, request.session_id
        )
        sources = build_sources(documents)
        llm = build_llm(streaming=True)
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Could not answer the question")
        raise HTTPException(status_code=502, detail=ANSWER_FAILED) from exc

    async def event_generator():
        try:
            async for chunk in llm.astream(messages):
                if chunk.content:
                    yield f"data: {json.dumps({'type': 'token', 'content': chunk.content})}\n\n"
            yield f"data: {json.dumps({'type': 'sources', 'content': sources})}\n\n"
            yield f"data: {json.dumps({'type': 'metadata', 'content': {'response_time': round(time.perf_counter() - started_at, 2), 'route': route, 'inspector': inspector.model_dump()}})}\n\n"
            yield f"data: {json.dumps({'type': 'done'})}\n\n"
        except Exception:
            logger.exception("The answer stream failed")
            yield f"data: {json.dumps({'type': 'error', 'content': ANSWER_FAILED})}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
