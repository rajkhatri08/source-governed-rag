import logging
import math
import os
import resource
import sys
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Request, Response, UploadFile, File, Form
from fastapi.datastructures import State
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel
from sqlalchemy.exc import OperationalError, SQLAlchemyError

from auth import reviewer_for, reviewer_tokens
from govern import is_expired
from db import (DuplicateDocument, count_questions_since, database_reachable, delete_document, document_exists,
                insert_document, read_document, read_documents, read_documents_to_index, read_governance_events,
                read_log_db, read_obligations, reinstate_document, retire_document, set_approved, set_doc_type)
from extract import EXTRACTOR_VERSION
from generate import new_client
from ingest import chunk_document
from pipeline import (ModelAccessDenied, ModelUnavailable, answer_question, chunk_rows, extract_and_store,
                      index_document, index_documents, stored_embeddings)
from retrieve import EMBEDDER, embed, new_index, onnx_settings, remove_from_index
from upload import DEFAULT_DOC_TYPE, MAX_UPLOAD_BYTES, DocType, UploadRejected, prepare_upload

load_dotenv()
# Logging is configured once, here, because api.py is what uvicorn loads. INFO, so that the timings and the startup
# and upload lines reach the log; each line says when it was written and how serious it is.
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)

STARTUP_RETRY_WAITS = [1, 2, 4, 8]  # seconds between attempts: Neon's free compute takes a moment to wake
INDEXING_FAILED = "indexing the document failed, so nothing was saved; please try again"
REINSTATE_FAILED = "reinstating the document failed, so nothing was changed; please try again"
# One document indexed at a time, by an upload or a reinstate: two large PDFs parsed and embedded at once could
# exhaust a 512 MB server.
UPLOAD_LOCK = threading.Lock()
# Each client address may try this many uploads in any hour. Until the final ship, uploads needed no token, and this
# was all that stood between the index and a flood of unapproved documents; since then it is a second guard, behind
# the reviewer token every upload needs.
UPLOADS_PER_HOUR = 10
HOUR = 3600  # seconds
# From the final ship: every question spends the model's prepaid credits, and the site's link may go public, so at
# most this many questions are answered in a day (UTC), across all visitors (QUERIES_PER_DAY overrides it).
DEFAULT_QUERIES_PER_DAY = 200
QUESTION_LOCK = threading.Lock()  # the day's count changes one question at a time (question_retry_after)


def question_limit(setting: str | None) -> int:
    """The daily question limit: QUERIES_PER_DAY if it is set, else the default. A bad value stops the app at startup,
    as a bad MAX_UPLOAD_CHUNKS does (upload.chunk_limit)."""
    if not setting:
        return DEFAULT_QUERIES_PER_DAY
    if not setting.strip().isdigit() or int(setting) < 1:
        raise ValueError(f"QUERIES_PER_DAY must be a whole number, at least 1: {setting!r} isn't")
    return int(setting)


QUERIES_PER_DAY = question_limit(os.getenv("QUERIES_PER_DAY"))


def peak_memory_mb() -> float:
    """The most memory this process has held at once since it started, in MB. It never goes down.

    ru_maxrss counts kilobytes on Linux (Render) and bytes on macOS.
    """
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (1024 * 1024) if sys.platform == "darwin" else peak / 1024


# Where Linux records a container's CPU limit (its cgroup): one file in cgroup v2, two in cgroup v1. Render's cpu.max
# says "15000 100000": 15 ms of CPU in every 100 ms, 0.15 of a CPU. os.cpu_count() counts the machine's CPUs instead.
CPU_LIMIT_FILES = ("/sys/fs/cgroup/cpu.max", "/sys/fs/cgroup/cpu/cpu.cfs_quota_us",
                   "/sys/fs/cgroup/cpu/cpu.cfs_period_us")


def cpu_settings(limit_files: tuple[str, ...] = CPU_LIMIT_FILES) -> str:
    """The CPUs this process sees and may use, and the container's CPU limit as written in its files, for the log."""
    limits = []
    for path in limit_files:
        try:
            limits.append(f"{path} {Path(path).read_text().strip()!r}")
        except OSError:  # not there (macOS, or the other cgroup version), or not readable
            continue
    return (f"CPUs: {os.cpu_count()} on the machine, {os.process_cpu_count()} usable by this process; "
            f"CPU limit: {', '.join(limits) or 'none found'}")


def log_onnx_settings() -> None:
    """Logs how ONNX Runtime runs the embedding model, once it is loaded.

    EMBEDDER.model, the model's ONNX Runtime session inside Chroma, isn't documented (requirements.txt pins chromadb).
    This line is only for diagnosis, so a failure to read it is logged and startup goes on.
    """
    try:
        logger.info(f"startup: {onnx_settings(EMBEDDER.model)}")
    except Exception:
        logger.exception("startup: ONNX Runtime's settings couldn't be read")


def read_documents_with_retry() -> list[dict]:
    """The documents to index at startup, retrying while the database wakes up.

    If the last attempt fails too, its error stops startup: the service doesn't run without its
    source of truth (fail fast), and Render restarts it.
    """
    for attempt, wait in enumerate(STARTUP_RETRY_WAITS, start=1):
        try:
            return read_documents_to_index()
        except OperationalError:
            logger.warning(f"database unreachable at startup (attempt {attempt}); retrying in {wait} s")
            time.sleep(wait)
    return read_documents_to_index()


@dataclass
class QuestionCount:
    """The questions asked on one day (UTC), for the daily limit (QUERIES_PER_DAY). Startup starts it from the audit
    log; from then on it is counted here, in memory, and changed only while QUESTION_LOCK is held."""
    day: date
    asked: int


def utc_now() -> datetime:
    """The current time in UTC: the daily question limit's clock. A function of its own, so a test can set the time."""
    return datetime.now(timezone.utc)


def questions_asked_today(now: datetime) -> QuestionCount:
    """Today's count for the daily question limit, from the audit log: every question answered since midnight UTC, a
    refusal included. So a restart, a deploy or a wake-up from sleep doesn't hand out a fresh day's questions.

    Read after the documents, so the database is awake. If it can't be read even so, the count starts at 0 and the log
    says why: the limit guards the model's credits, and refusing every question until the next restart would be worse
    than allowing up to one more day's worth.
    """
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        asked = count_questions_since(midnight)
    except SQLAlchemyError:
        logger.exception("startup: today's questions couldn't be counted, so the daily limit counts from 0")
        asked = 0
    logger.info(f"startup: {asked} questions asked today (UTC), of at most {QUERIES_PER_DAY}")
    return QuestionCount(day=now.date(), asked=asked)


def load_reviewers() -> dict[str, str]:
    """REVIEWER_TOKENS, read once at startup. A malformed value means no reviewers, not no service.

    Stopping instead would fail the deploy, and Render would go on running the previous code, which has no login at
    all; with no reviewers, the site still answers questions and refuses every governance change (fail closed).
    The log says what is wrong, or how many tokens there are, and never quotes one.
    """
    try:
        reviewers = reviewer_tokens(os.getenv("REVIEWER_TOKENS"))
    except ValueError as e:
        logger.error(f"startup: {e}; until it is fixed, every governance change will be refused")
        return {}
    if reviewers:
        logger.info(f"startup: reviewer tokens configured: {len(reviewers)}")
    else:
        logger.warning("startup: REVIEWER_TOKENS is empty or not set, so every governance change will be refused")
    return reviewers


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Runs once, before the first request is served: load the embedding model, index the text stored in Postgres."""
    started = time.perf_counter()
    # What the server has to run on. On Render's free instance that is a share of one CPU of a larger machine, and
    # embedding is the CPU-heavy part of every question and upload.
    logger.info(f"startup: {cpu_settings()}")
    # The one embedding model every question, upload and re-embedding uses (retrieve.EMBEDDER), loaded now so
    # that the first question doesn't wait for it: on Render, whose disk is ephemeral, that includes downloading it.
    try:
        embed(["warm-up"])
    except Exception:
        logger.exception("loading the embedding model failed at startup; the first question will try again")
    else:
        logger.info(f"startup: embedding model ready in {time.perf_counter() - started:.1f} s")
        log_onnx_settings()
    app.state.client = new_client(os.getenv("GOOGLE_API_KEY"))
    app.state.reviewers = load_reviewers()
    app.state.recent_uploads = {}  # each client address's uploads in the last hour (upload_retry_after)
    app.state.collection = new_index()
    indexed, failed = index_documents(app.state.collection, read_documents_with_retry())
    app.state.indexed_documents = set(indexed)
    app.state.failed_documents = failed
    app.state.questions_today = questions_asked_today(utc_now())  # from the final ship: the daily question limit
    logger.info(f"startup: index ready in {time.perf_counter() - started:.1f} s: {len(indexed)} documents, "
                f"{app.state.collection.count()} chunks, {len(failed)} failed; peak memory {peak_memory_mb():.0f} MB")
    yield


app = FastAPI(lifespan=lifespan)


# Registered before CORSMiddleware on purpose: Starlette puts the middleware added last on the outside, so CORS
# wraps this one, and a 500 made here leaves with CORS headers the dashboard needs to read it. An exception that
# nothing catches is answered by Starlette outside CORS instead: the browser hides that reply, and a bug looks
# like "backend unreachable".
@app.middleware("http")
async def internal_error(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
    """Any exception a route didn't handle: the traceback goes to the log, the client gets a fixed message."""
    try:
        return await call_next(request)
    except Exception:
        # !r: a path is decoded, so a filename with %0A in it could otherwise start a fake line in the log
        logger.exception(f"unhandled error on {request.method} {request.url.path!r}")
        return JSONResponse(status_code=500, content={"detail": "internal error"})


# Each origin is named; there is no allow_origin_regex. A pattern matching *.vercel.app would let anyone's Vercel
# project call the API from its visitors' browsers.
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:3000",  # npm run dev
        "https://compliance-dashboard-omega-amber.vercel.app",  # the dashboard
        "https://compliance-dashboard-rajte.vercel.app",  # Vercel's other address for the same dashboard
    ],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(ModelUnavailable)
async def model_unavailable(request: Request, exc: ModelUnavailable) -> JSONResponse:
    """The model is busy, failing or out of reach: 503, which tells the client that a retry may work.

    Exception handlers run inside CORS, so the dashboard can read this reply too.
    """
    logger.warning(f"model unavailable: {exc}")
    return JSONResponse(status_code=503, content={"detail": "model unavailable, please retry"})


MODEL_ACCESS_DENIED = "the model provider rejected this server's access, so retrying won't help until it's fixed"


@app.exception_handler(ModelAccessDenied)
async def model_access_denied(request: Request, exc: ModelAccessDenied) -> JSONResponse:
    """The model provider rejected this server's access (Ship 3.1): a bad key, its billing (prepayment credits used up:
    fixed in AI Studio's billing), its location or a permission. 502, not 503: a 503 says a retry may work, and here
    none will until someone fixes the access. Logged in Google's words, without a traceback, since it isn't a bug.

    Exception handlers run inside CORS, so the dashboard can read this reply too. No audit row: the model is asked
    before the audit write, as for the 503.
    """
    logger.error(f"model access denied: {exc}")
    return JSONResponse(status_code=502, content={"detail": MODEL_ACCESS_DENIED})


class Query(BaseModel):
    question: str


@app.get("/health")
def health(request: Request):
    """Always HTTP 200, so a database blip doesn't get the service restarted; "degraded" says what's wrong."""
    database = database_reachable()
    failed = request.app.state.failed_documents
    return {
        "status": "ok" if database and not failed else "degraded",
        "database": database,
        "documents_indexed": len(request.app.state.indexed_documents),
        "chunks_indexed": request.app.state.collection.count(),
        "failed_documents": failed,
    }


# Reads "Authorization: Bearer <token>", and gives /docs its Authorize button. auto_error=False, so that a missing
# header, or one of another scheme, gets the same 401 as a wrong token, from reviewer() below.
BEARER = HTTPBearer(auto_error=False)


def reviewer_name(request: Request, credentials: HTTPAuthorizationCredentials | None) -> str | None:
    """The name of the reviewer whose token came with the request, or None: no token, a wrong one, or none configured.
    The token is compared with every configured one in constant time (auth.reviewer_for)."""
    return reviewer_for(credentials.credentials if credentials else "", request.app.state.reviewers)


def reviewer(request: Request, credentials: HTTPAuthorizationCredentials | None = Depends(BEARER)) -> str:
    """The name of the reviewer whose token came with the request; otherwise 401, before the route runs.

    The routes that change governance depend on it, and from the final ship /upload too. A missing token, a wrong one
    and none configured all get the same answer, and the log never holds the token sent.
    """
    name = reviewer_name(request, credentials)
    if name is None:
        logger.warning(f"refused {request.method} {request.url.path!r}: no valid reviewer token")
        raise HTTPException(status_code=401, detail="a reviewer token is required",
                            headers={"WWW-Authenticate": "Bearer"})
    return name


def seconds_until_midnight(now: datetime) -> int:
    """Whole seconds from `now`, in UTC, until the next midnight UTC, at least 1: when the daily question limit
    resets, for Retry-After."""
    midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(1, math.ceil((midnight - now).total_seconds()))


def question_retry_after(count: QuestionCount, now: datetime, by_reviewer: bool) -> int | None:
    """None if this question may be answered, and it is counted; otherwise the seconds until the limit resets.

    `count` is the day's (app.state.questions_today), started again at the first question of a new day (UTC). A
    reviewer's question is counted but never refused. A refused one isn't counted: it cost nothing. Called only while
    QUESTION_LOCK is held, since questions run in worker threads at the same time.
    """
    if count.day != now.date():
        count.day, count.asked = now.date(), 0
    if count.asked >= QUERIES_PER_DAY and not by_reviewer:
        return seconds_until_midnight(now)
    count.asked += 1
    return None


@app.post("/query")
def query(q: Query, request: Request, credentials: HTTPAuthorizationCredentials | None = Depends(BEARER)):
    """ModelUnavailable becomes a 503 (model_unavailable); any other failure, a 500 (internal_error).

    From the final ship, at most QUERIES_PER_DAY questions are answered a day (UTC), across all visitors; past that,
    429 with Retry-After, before anything is embedded, read or sent to the model. A question sent with a valid
    reviewer token is counted but never refused, so a stranger who uses up the day's questions can't stop a demo. A
    wrong or stale token gets no 401 here, since anyone may ask: that question is counted like anyone's.
    """
    if not q.question.strip():
        raise HTTPException(status_code=400, detail="question cannot be empty")
    by_reviewer = reviewer_name(request, credentials) is not None
    with QUESTION_LOCK:
        retry_after = question_retry_after(request.app.state.questions_today, utc_now(), by_reviewer)
    if retry_after is not None:
        logger.warning(f"refused a question: today's {QUERIES_PER_DAY} questions are used up")
        raise HTTPException(status_code=429,
                            detail=f"today's questions are used up: the limit is {QUERIES_PER_DAY} a day, and it "
                                   f"resets at 00:00 UTC",
                            headers={"Retry-After": str(retry_after)})
    return answer_question(q.question, request.app.state.collection, request.app.state.client)


@app.get("/documents")
def documents():
    docs = read_documents()
    for d in docs:
        d["expired"] = is_expired(d["review_date"])
    return {"count": len(docs), "documents": docs}


@app.get("/documents/{filename}/obligations")
def obligations(filename: str):
    """A document's obligations as the current extractor found them and code verified them (P2.2), with its extraction
    status: what a reviewer reads before approving. Public, like /documents, because this is a demo."""
    result = read_obligations(filename, EXTRACTOR_VERSION)
    if result is None:
        raise HTTPException(status_code=404, detail="document not found")
    return result


def upload_retry_after(recent: dict[str, deque], client: str, now: float) -> int | None:
    """None if `client` may upload now, and this upload is counted; otherwise the seconds until it may.

    `recent` holds each client address's uploads in the last HOUR, as time.monotonic() readings, oldest first.
    A refused upload isn't counted: it cost nothing. Called only while UPLOAD_LOCK is held, so `recent` needs no
    lock of its own.
    """
    uploads = recent.setdefault(client, deque())
    while uploads and uploads[0] <= now - HOUR:
        uploads.popleft()  # older than an hour: no longer counted
    if len(uploads) >= UPLOADS_PER_HOUR:
        return int(uploads[0] + HOUR - now) + 1  # when the oldest one leaves the hour
    uploads.append(now)
    return None


@app.post("/upload")
def upload(
    request: Request,
    file: UploadFile = File(...),
    owner: str = Form(...),
    version: str = Form(...),
    review_date: str = Form(...),
    # From P2.1. A client that doesn't send it, as the dashboard before P2.1 doesn't, uploads an internal policy.
    doc_type: str = Form(DEFAULT_DOC_TYPE),
    actor: str = Depends(reviewer),  # from the final ship
):
    """Check everything, embed, then one insert, then index, then extract its obligations. A failed upload leaves
    nothing behind; a failed extraction doesn't fail the upload.

    A plain `def`, not `async def`: FastAPI runs it in a worker thread, so parsing and embedding a
    large PDF don't hold up other requests. Nothing is written to disk. One document is indexed at a
    time: an upload or a reinstate arriving meanwhile is refused with 503.

    From the final ship, uploading needs a reviewer token: before, anyone with the link could upload into
    production, and a stranger's document would turn up in a demo, BRONZE but still there. Without one, 401 before
    the route runs, so nothing is stored or counted (FastAPI has received the file by then). A reviewer's client
    address may still upload UPLOADS_PER_HOUR times in an hour, rejected files included; then 429.
    """
    if not UPLOAD_LOCK.acquire(blocking=False):
        raise indexing_busy()
    started = time.perf_counter()
    try:
        # The address uvicorn reports. On Render that is the visitor's, from X-Forwarded-For, only once
        # FORWARDED_ALLOW_IPS=* is set (Ship 2); otherwise it is Render's proxy, the same for every visitor.
        client = request.client.host if request.client else "unknown"
        retry_after = upload_retry_after(request.app.state.recent_uploads, client, time.monotonic())
        if retry_after is not None:
            raise HTTPException(status_code=429, detail=f"too many uploads from this address: at most "
                                                        f"{UPLOADS_PER_HOUR} an hour; please try again later",
                                headers={"Retry-After": str(retry_after)})
        data = file.file.read(MAX_UPLOAD_BYTES + 1)  # one byte over the limit is enough to know it's too big
        # Peak memory is logged before and after: it only ever rises, so a rise between the two lines is this
        # upload's own. Render's free tier shows no memory graph, so these lines are the measurement.
        logger.info(f"upload received: {len(data):,} bytes; peak memory so far {peak_memory_mb():.0f} MB")
        result = process_upload(request.app.state, file.filename, data,
                                owner=owner, version=version, review_date=review_date, doc_type=doc_type)
    finally:
        UPLOAD_LOCK.release()
    logger.info(f"upload stored {result['filename']} by {actor}: {result['chunks']} chunks in "
                f"{time.perf_counter() - started:.1f} s; peak memory {peak_memory_mb():.0f} MB")
    return result


def indexing_busy() -> HTTPException:
    """The 503 for a request that would index a document while an upload or a reinstate holds UPLOAD_LOCK."""
    return HTTPException(status_code=503, detail="another document is being indexed; please try again in a few minutes",
                         headers={"Retry-After": "60"})


def already_exists(filename: str) -> HTTPException:
    return HTTPException(status_code=409, detail=f"a document named {filename} already exists")


def process_upload(state: State, raw_name: str | None, data: bytes, *, owner: str, version: str,
                   review_date: str, doc_type: str = DEFAULT_DOC_TYPE) -> dict:
    """Prepare, embed, insert, index, extract: the upload itself, run while UPLOAD_LOCK is held. `state` is app.state."""
    try:
        prepared = prepare_upload(raw_name, data, owner=owner, version=version, review_date=review_date,
                                  doc_type=doc_type)
    except UploadRejected as e:
        raise HTTPException(status_code=e.status, detail=e.message)

    # A quick check, so a duplicate isn't embedded for minutes first. Postgres's unique constraint still decides:
    # two uploads of one name can both pass this check, and the second one's insert then gets the 409.
    if document_exists(prepared.filename):
        raise already_exists(prepared.filename)

    # The slow, memory-hungry step comes before anything is stored: if the server dies here, nothing is left
    # behind for the next start to trip over.
    try:
        embeddings = embed(prepared.chunks)
    except Exception:
        logger.exception(f"embedding the upload {prepared.filename} failed; nothing was stored")
        raise HTTPException(status_code=500, detail=INDEXING_FAILED)

    try:
        document_id = insert_document(filename=prepared.filename, owner=prepared.owner, version=prepared.version,
                                      review_date=prepared.review_date, doc_type=prepared.doc_type,
                                      content=prepared.content,
                                      content_sha256=prepared.content_sha256,
                                      injection_flags=prepared.injection_flags,
                                      chunks=chunk_rows(prepared.filename, prepared.chunks, embeddings))
    except DuplicateDocument:
        raise already_exists(prepared.filename)

    try:
        index_document(state.collection, prepared.filename, prepared.chunks, embeddings)
    except Exception:
        # Whatever failed, the upload must not half-exist: remove the row (its chunks go with it), then report it.
        logger.exception(f"indexing the upload {prepared.filename} failed; removing its row")
        delete_document(document_id)
        raise HTTPException(status_code=500, detail=INDEXING_FAILED)
    state.indexed_documents.add(prepared.filename)
    if prepared.injection_flags:
        logger.warning(f"upload {prepared.filename}: instruction-like text found: {prepared.injection_flags}")

    # From P2.2: the document's obligations, once it is stored and searchable. One attempt, because a visitor is
    # waiting; it never raises, and a failure is recorded on the document for extract_all.py to try again.
    extraction = extract_and_store(state.client, document_id, prepared.filename, prepared.chunks)
    return {"filename": prepared.filename, "chunks": len(prepared.chunks), "approved": False,
            "doc_type": prepared.doc_type, "extraction_status": extraction["status"],
            "obligations": extraction["accepted"], "injection_flags": prepared.injection_flags}


@app.get("/reviewer")
def current_reviewer(actor: str = Depends(reviewer)):
    """The name of the reviewer whose token came with the request; otherwise the governance routes' 401.

    The dashboard calls it when someone signs in, so a mistyped token is refused at once, not by the first change it
    tries. It tells a caller nothing more than a 401 from the approve route already does.
    """
    logger.info(f"reviewer token checked: {actor}")
    return {"reviewer": actor}


@app.post("/documents/{filename}/approve")
def approve(filename: str, actor: str = Depends(reviewer)):
    if not set_approved(filename, True, actor=actor):
        raise HTTPException(status_code=404, detail="document not found")
    logger.info(f"{actor} approved {filename!r}")
    return {"filename": filename, "approved": True}


@app.post("/documents/{filename}/unapprove")
def unapprove(filename: str, actor: str = Depends(reviewer)):
    if not set_approved(filename, False, actor=actor):
        raise HTTPException(status_code=404, detail="document not found")
    logger.info(f"{actor} revoked the approval of {filename!r}")
    return {"filename": filename, "approved": False}


class DocTypeChange(BaseModel):
    doc_type: DocType  # regulation or internal_policy: any other value is refused with 422 before the route runs


@app.post("/documents/{filename}/doc-type")
def change_doc_type(filename: str, change: DocTypeChange, actor: str = Depends(reviewer)):
    """Set a document's type and record who did it (P2.1); a promotion to regulation also revokes the approval.

    A governance change like approve: from Phase 2, a regulation sets the floor that internal policies are checked
    against, so a document made one needs approving again (db.set_doc_type). A demotion keeps the approval. The type
    an upload chose counts only once a reviewer approves the document, and this route corrects it.
    """
    state = set_doc_type(filename, change.doc_type, actor=actor)
    if state is None:
        raise HTTPException(status_code=404, detail="document not found")
    logger.info(f"{actor} set the type of {filename!r} to {change.doc_type}; approved: {state['approved']}")
    return {"filename": filename, "doc_type": state["doc_type"], "approved": state["approved"]}


@app.post("/documents/{filename}/retire")
def retire(filename: str, request: Request, actor: str = Depends(reviewer)):
    """Postgres first, then the document's chunks leave the index: it stops answering from the next question.

    In that order because each question's governance read drops a retired document's chunks anyway: if removing
    them failed, answers would still be right, and retiring again is safe. Deleting them matters all the same: left
    in the index, they would still take places in a question's top 5.
    """
    if not retire_document(filename, actor=actor):
        raise HTTPException(status_code=404, detail="document not found")
    state = request.app.state
    removed = remove_from_index(state.collection, filename)
    state.indexed_documents.discard(filename)
    # One that failed to index at startup is no longer expected in the index, so /health stops reporting it
    state.failed_documents = [failure for failure in state.failed_documents if failure["filename"] != filename]
    logger.info(f"{actor} retired {filename!r}: {removed} chunks removed from the index")
    return {"filename": filename, "retired": True}


@app.post("/documents/{filename}/reinstate")
def reinstate(filename: str, request: Request, actor: str = Depends(reviewer)):
    """Bring a retired document back into the index, unapproved: it needs a fresh approval (design principle 6).

    A plain `def`, like /upload, and for the same reason: a document whose vectors were never stored is embedded
    again, which can take minutes on the free server. It holds UPLOAD_LOCK meanwhile.
    """
    if not UPLOAD_LOCK.acquire(blocking=False):
        raise indexing_busy()
    try:
        return process_reinstate(request.app.state, filename, actor)
    finally:
        UPLOAD_LOCK.release()


def process_reinstate(state: State, filename: str, actor: str) -> dict:
    """Check, index the stored text, then one transaction: active and unapproved. A failure changes nothing.

    Indexed first, committed second, the reverse of an upload: until the commit the row still says retired, so a
    question asked meanwhile drops these chunks (pipeline.governed_chunks), and a failed commit is undone exactly by
    taking them out of the index again.
    """
    started = time.perf_counter()
    doc = read_document(filename)
    if doc is None:
        raise HTTPException(status_code=404, detail="document not found")
    if doc["retired"] is not True:
        # Reinstating an active document would silently revoke its approval
        raise HTTPException(status_code=409, detail="document is not retired")
    if not doc["content"]:
        raise HTTPException(status_code=409, detail="document has no stored text, so it can't be reinstated")

    chunks = chunk_document(doc["content"])
    try:
        embeddings = stored_embeddings(doc, chunks)
        if embeddings is None:
            logger.info(f"embedding {filename!r} again: no stored vectors match its chunks")
            embeddings = embed(chunks)
        index_document(state.collection, filename, chunks, embeddings)
        stored = reinstate_document(doc["id"], chunk_rows(filename, chunks, embeddings), actor=actor)
    except Exception:
        # Whatever failed, the document must stay as it was: retired, and out of the index.
        logger.exception(f"reinstating {filename!r} failed; taking its chunks out of the index again")
        remove_from_index(state.collection, filename)
        raise HTTPException(status_code=500, detail=REINSTATE_FAILED)
    state.indexed_documents.add(filename)
    logger.info(f"{actor} reinstated {filename!r}, unapproved: {len(chunks)} chunks indexed in "
                f"{time.perf_counter() - started:.1f} s, {stored} vectors stored")
    return {"filename": filename, "retired": False, "approved": False, "chunks": len(chunks)}


@app.get("/audit")
def audit():
    log = read_log_db()
    return {"count": len(log), "entries": log}


@app.get("/governance-events")
def governance_events(filename: str | None = None):
    """Who changed a document's governance, when, and its state before and after, newest first; every document's
    without `filename`. Public, like /audit, because this is a demo (readme.md, the security note)."""
    events = read_governance_events(filename)
    return {"count": len(events), "events": events}
