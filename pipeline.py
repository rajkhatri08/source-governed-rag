"""The question-answering pipeline, shared by the API and the evaluation; and from P2.2, storing a document's
extracted obligations, shared by /upload and extract_all.py."""
import logging
import re
import time
from collections import Counter
from collections.abc import Callable, Sequence
from datetime import date

import httpx
from chromadb import Collection
from google import genai
from google.genai import errors, types
from sqlalchemy.exc import SQLAlchemyError

from db import (log_query_db, mark_extraction_failed, read_chunk_obligations, read_governance, read_stored_vectors,
                save_obligations)
from extract import (EXTRACTOR_VERSION, ExtractionFailed, call_extractor, claims_from_reply, read_reply,
                     token_counts, verify_claims)
from generate import generate_answer
from govern import (NO_RELEVANT_SOURCE, RELEVANCE_CUTOFF, classify, compare_obligations, governance_state, is_refusal,
                    source_warnings)
from ingest import chunk_document, chunk_heading
from retrieve import (EMBEDDING_MODEL, add_to_index, content_hash, embed, embed_question, make_chunk_id,
                      search_by_vector)

logger = logging.getLogger(__name__)

TOP_K = 5
NO_SOURCE_ANSWER = "No sufficiently relevant source found."
REFUSAL_ANSWER = "The sources found don't contain the answer to this question."
# HTTP codes meaning the model's service is busy or failing right now, not that our request is wrong: the ones
# google-genai itself retries on. Any other APIError (a bad request) is a fault to fix, not an outage.
MODEL_UNAVAILABLE_CODES = (408, 429, 500, 502, 503, 504)
# From Ship 3.1: Google rejecting this server's access to the model, which no retry fixes until someone fixes the
# access (access_denied): 401, 403 or 404 (credentials, permission, a model this key can't use), or 402 (billing: the
# project's prepayment credits are used up, fixed in AI Studio's billing). Also a 429 saying so, as Google has been
# reported to send it (any other 429 is the rate limit: busy, retried), a 400 FAILED_PRECONDITION (a location or
# billing the API doesn't serve), and a 400 INVALID_ARGUMENT whose ErrorInfo reason is API_KEY_INVALID (a bad key,
# checked with a made-up key on 5 Dec). Any other 400 stays a fault to fix: our request was wrong.
ACCESS_DENIED_CODES = (401, 402, 403, 404)
CREDITS_DEPLETED = "prepayment credits are depleted"
KEY_LIKE = re.compile(r"AIza[0-9A-Za-z_\-]{20,}")  # Google API keys start "AIza": never logged, in case one is quoted

GenerateFunction = Callable[[genai.Client, str, list[tuple[str, str]]], str]  # generate_answer's signature
# The governance of a chunk whose document has no row in Postgres: nothing is known about it, so it counts as
# unapproved and as having no valid review date (fail closed).
NO_ROW = {"approved": None, "retired": None, "review_date": None, "injection_flags": None}


class ModelUnavailable(Exception):
    """The model can't answer right now: its service is busy or failing, or it can't be reached. The API sends 503."""


class ModelAccessDenied(Exception):
    """The model provider rejected this server's access (Ship 3.1): a bad key, its billing (prepayment credits used up),
    its location, or a permission. Retrying won't help until someone fixes it; the API sends 502. Its text is
    "<code> <status> <message>", Google's own words with anything shaped like an API key replaced (described)."""


def error_reasons(error: errors.APIError) -> set[str]:
    """The reasons in an error's ErrorInfo entries (google.rpc.ErrorInfo, in the response the SDK keeps as `details`).
    Read defensively: details missing or shaped differently give none, so the error falls through to the 500 path
    rather than raising here."""
    details = error.details
    body = details.get("error") if isinstance(details, dict) else None
    entries = body.get("details") if isinstance(body, dict) else None
    if not isinstance(entries, list):
        return set()
    return {entry["reason"] for entry in entries
            if isinstance(entry, dict) and isinstance(entry.get("reason"), str)
            and str(entry.get("@type", "")).endswith("google.rpc.ErrorInfo")}


def access_denied(error: errors.APIError) -> bool:
    """Whether Google rejected this server's access, as against our request being wrong or the model being busy."""
    if error.code in ACCESS_DENIED_CODES:
        return True
    if error.code == 429:
        return CREDITS_DEPLETED in str(error.message).lower()
    if error.code == 400:
        return error.status == "FAILED_PRECONDITION" or (
            error.status == "INVALID_ARGUMENT" and "API_KEY_INVALID" in error_reasons(error))
    return False


def described(error: errors.APIError) -> str:
    """An error in Google's own words, "<code> <status> <message>", with anything shaped like an API key replaced."""
    return KEY_LIKE.sub("[key]", f"{error.code} {error.status} {error.message}")


def ms_since(start: float) -> int:
    """Whole milliseconds since `start`, a time.perf_counter() reading."""
    return round((time.perf_counter() - start) * 1000)


def call_model[T](call: Callable[..., T], *args) -> T:
    """The model's reply: call(*args). Its outages become ModelUnavailable; from Ship 3.1, Google rejecting this
    server's access becomes ModelAccessDenied; anything else, a bug included, propagates as it is.

    answer_question passes generate_answer and its arguments; from P2.2, extract_and_store passes extract.call_extractor.
    T stands for whatever the call returns: an answer's text, or an extraction's whole response.
    """
    try:
        return call(*args)
    except errors.APIError as e:
        if access_denied(e):
            # from None: the SDK's own error text holds Google's whole response, which no log may print in case it
            # quotes the key. described() keeps the code, status and message.
            raise ModelAccessDenied(described(e)) from None
        if e.code in MODEL_UNAVAILABLE_CODES:
            raise ModelUnavailable(f"the model returned HTTP {e.code}") from e
        raise
    except httpx.TransportError as e:
        # A timeout or a connection that failed: no HTTP reply at all. The SDK lets httpx's own errors through.
        raise ModelUnavailable(f"the model couldn't be reached ({type(e).__name__})") from e


def chunk_ids_and_metadata(filename: str, chunks: list[str]) -> tuple[list[str], list[dict]]:
    """The index ids and metadata for one document's chunks: which document and which chunk, nothing about governance.

    Approval, review date and retirement live only in Postgres, which answer_question reads for every question, so
    a change there counts from the next question on. A copy of them in the index would go stale.
    """
    ids = []
    metadatas = []
    for index, chunk in enumerate(chunks):
        ids.append(make_chunk_id(filename, index, chunk))
        metadatas.append({"source": filename, "chunk_index": index, "content_hash": content_hash(chunk)})
    return ids, metadatas


def chunk_rows(filename: str, chunks: list[str], embeddings: list[list[float]]) -> list[dict]:
    """The document_chunks rows for one document: each chunk's id, text, hash and vector."""
    return [{"chunk_id": make_chunk_id(filename, index, chunk), "chunk_index": index,
             "content_hash": content_hash(chunk), "chunk_text": chunk, "embedding": embedding,
             "embedding_model": EMBEDDING_MODEL}
            for index, (chunk, embedding) in enumerate(zip(chunks, embeddings))]


def obligation_rows(filename: str, chunks: list[str], accepted: list[dict]) -> list[dict]:
    """The obligations rows for one document's accepted claims (P2.2): each claim's own fields and hours, and the id
    and hash of the chunk its number names. The model never writes an id or a hash."""
    return [{"chunk_id": make_chunk_id(filename, claim["chunk"], chunks[claim["chunk"]]),
             "chunk_hash": content_hash(chunks[claim["chunk"]]), "topic": claim["topic"],
             "obligation": claim["obligation"], "recipient": claim["recipient"], "value": claim["value"],
             "unit": claim["unit"], "hours": claim["hours"], "quote": claim["quote"]}
            for claim in accepted]


def call_extractor_with_retry(client: genai.Client, chunks: list[str],
                              retry_waits: Sequence[int]) -> types.GenerateContentResponse:
    """extract.call_extractor through call_model, waiting retry_waits[i] seconds after the i-th ModelUnavailable.

    If the last attempt fails too, its ModelUnavailable propagates.
    """
    for wait in retry_waits:
        try:
            return call_model(call_extractor, client, chunks)
        except ModelUnavailable as e:
            logger.warning(f"extraction: {e}; trying again in {wait} s")
            time.sleep(wait)
    return call_model(call_extractor, client, chunks)


def extraction_failed(document_id: int, filename: str) -> dict:
    """Record that a document's extraction failed, so extract_all.py tries it again; the result to report."""
    try:
        mark_extraction_failed(document_id)
    except Exception:
        logger.exception(f"recording that extracting {filename!r} failed also failed: it stays unextracted, which "
                         "extract_all.py picks up too")
    return {"status": "failed", "accepted": 0, "rejected": 0}


def extract_and_store(client: genai.Client, document_id: int, filename: str, chunks: list[str],
                      retry_waits: Sequence[int] = ()) -> dict:
    """Extract one document's obligations, check them, and store those that pass: {"status", "accepted", "rejected"},
    and from Ship 3.1 "access_denied" (the reason) when the provider rejected this server's access.

    From P2.2, for /upload, which tries once because a visitor is waiting, and extract_all.py, which waits for a busy
    model (retry_waits). Never raises: a failure is logged and recorded as "failed", for extract_all.py, so an upload
    can't fail because of its extraction. A rejected claim is logged with its reason, never its quote: an uploaded
    document may hold personal data.
    """
    started = time.perf_counter()
    try:
        response = call_extractor_with_retry(client, chunks, retry_waits)
        text, finish_reason = read_reply(response)
        accepted, rejected = verify_claims(claims_from_reply(text, finish_reason), chunks)
        stored = save_obligations(document_id, obligation_rows(filename, chunks, accepted), EXTRACTOR_VERSION)
    except ModelAccessDenied as e:
        # From Ship 3.1: the provider rejected this server's access. No traceback (it isn't a bug), and the reason goes
        # back to extract_all.py, which stops: every other document would be refused the same way.
        logger.warning(f"extracting the obligations of {filename!r} failed: model access denied: {e}")
        return {**extraction_failed(document_id, filename), "access_denied": str(e)}
    except (ModelUnavailable, ExtractionFailed) as e:
        # Expected: the model was busy or out of reach, or its reply couldn't be used. No traceback needed.
        logger.warning(f"extracting the obligations of {filename!r} failed: {e}")
        return extraction_failed(document_id, filename)
    except Exception:
        # Anything else, a bug or the database: the traceback goes to the log
        logger.exception(f"extracting the obligations of {filename!r} failed")
        return extraction_failed(document_id, filename)
    for rejection in rejected:
        item = rejection["claim"] if isinstance(rejection["claim"], dict) else {}
        logger.info(f"extraction of {filename!r} rejected a claim: {rejection['reason']} (chunk {item.get('chunk')!r}, "
                    f"topic {item.get('topic')!r}, value {item.get('value')!r}, unit {item.get('unit')!r})")
    if not stored:
        logger.info(f"{filename!r} was already extracted by extractor {EXTRACTOR_VERSION}, by another run: "
                    "this run's obligations weren't stored")
    reasons = dict(Counter(rejection["reason"] for rejection in rejected))
    logger.info(f"extracted {filename!r}: {len(accepted)} obligations kept, {len(rejected)} rejected {reasons} in "
                f"{time.perf_counter() - started:.1f} s; tokens {token_counts(response)}; finish reason {finish_reason}")
    return {"status": "done", "accepted": len(accepted), "rejected": len(rejected)}


def index_document(collection: Collection, filename: str, chunks: list[str], embeddings: list[list[float]]) -> None:
    """Add one document's chunks, with their vectors, to the index. Startup, /upload and reinstate use it."""
    ids, metadatas = chunk_ids_and_metadata(filename, chunks)
    add_to_index(collection, ids, chunks, metadatas, embeddings)


def stored_embeddings(doc: dict, chunks: list[str]) -> list[list[float]] | None:
    """The stored vectors of exactly these chunks, in order, or None unless every chunk has one.

    A vector counts only if the current model computed it from the same text (same id, same full
    hash). If the chunker or the model has changed since, or nothing was stored, it's None, and
    the caller embeds the document again: slower, never stale.
    """
    try:
        stored = read_stored_vectors(doc["id"], EMBEDDING_MODEL)
    except SQLAlchemyError:
        # The stored vectors are a cache: if they can't be read, embedding again costs time, not answers.
        logger.exception(f"reading the stored vectors of {doc['filename']} failed")
        return None
    embeddings = []
    for index, chunk in enumerate(chunks):
        hash_and_vector = stored.get(make_chunk_id(doc["filename"], index, chunk))
        if hash_and_vector is None or hash_and_vector[0] != content_hash(chunk):
            return None
        embeddings.append(hash_and_vector[1])
    return embeddings


def index_documents(collection: Collection, docs: list[dict]) -> tuple[list[str], list[dict]]:
    """Index each document's stored text, one document at a time, so one failure can't stop the rest.

    Uses each document's stored vectors when they match its chunks, and embeds it otherwise.
    Returns the filenames indexed and the failures as {filename, reason}. A reason is a short fixed
    phrase, safe for /health to show; the details go to the log.
    """
    indexed = []
    failed = []
    for d in docs:
        if not d["content"]:
            logger.warning(f"not indexing {d['filename']}: no stored content (run backfill_content.py)")
            failed.append({"filename": d["filename"], "reason": "no stored content"})
            continue
        try:
            chunks = chunk_document(d["content"])
            embeddings = stored_embeddings(d, chunks)
            if embeddings is None:
                logger.warning(f"re-embedding {d['filename']}: no stored vectors match its chunks "
                               "(run backfill_vectors.py)")
                embeddings = embed(chunks)
            index_document(collection, d["filename"], chunks, embeddings)
        except Exception:
            # The index and its embedding model can fail in many ways; one bad document must not
            # stop startup. The traceback goes to the log, and /health lists the document.
            logger.exception(f"indexing {d['filename']} failed at startup")
            failed.append({"filename": d["filename"], "reason": "indexing failed"})
            continue
        indexed.append(d["filename"])
    return indexed, failed


def governed_chunks(chunks: list[dict], states: dict[str, dict]) -> list[dict]:
    """The chunks an answer may use, each with its document's approval and review date as Postgres holds them now.

    `states` is read_governance's result for these chunks' documents. A retired document's chunk is dropped: retire
    removes a document's chunks from the index, so finding one means the index and Postgres disagree, and Postgres
    decides. A chunk whose document has no row is kept, as unapproved (NO_ROW). Both are logged as errors.
    """
    governed = []
    for chunk in chunks:
        state = states.get(chunk["source"])
        if state is None:
            logger.error(f"{chunk['chunk_id']!r} is in the index, but its document has no row: counted as unapproved")
            state = NO_ROW
        # `is True`, as startup reads it: a NULL there means an active document, which startup indexed
        if state["retired"] is True:
            logger.error(f"{chunk['chunk_id']!r} is in the index, but its document is retired: not used")
            continue
        governed.append({**chunk, "approved": state["approved"], "review_date": state["review_date"],
                         "injection_flags": state["injection_flags"]})  # from P3.1
    return governed


def chunk_claims(chunks: list[dict], stored: dict[str, list[dict]]) -> list[dict]:
    """The stored claims of the chunks an answer may use, in the order the chunks were retrieved, each with its chunk's
    source, id and heading: what govern.compare_obligations compares (P2.4).

    `stored` is read_chunk_obligations' result for these chunks. A claim takes its source from its chunk: the name
    governance was read for. From P2.5 it also takes its chunk's heading ("Art. 33 GDPR"; None without one), so the
    compliance check can say where it comes from.
    """
    return [{"source": chunk["source"], "chunk_id": chunk["chunk_id"], "heading": chunk_heading(chunk["text"]), **claim}
            for chunk in chunks for claim in stored.get(chunk["chunk_id"], [])]


def answer_question(question: str, collection: Collection, client: genai.Client,
                    today: date | None = None, generate: GenerateFunction = generate_answer) -> dict:
    """Answer one question from the chunks that pass the relevance filter, and write its audit row.

    Returns the dict /query sends. The passing chunks' governance is read from Postgres for every question, so an
    approval, a revocation or a retirement counts from the next question. From P2.4 their stored obligations are read
    too, and compared: `conflicts` says where the sources disagree, beside the tier, which they never change.
    `today` fixes the date for review checks (the eval passes one); `generate` replaces the model call (the eval
    passes a cached one).
    Raises ModelUnavailable if the model can't answer right now (see call_model). If Postgres can't be read, its
    error propagates before the model is asked: no answer without its governance, or its conflicts.
    """
    started = time.perf_counter()
    # Retrieval in its two steps, timed apart for the log: embedding the question (at its own length), then searching
    # the index by its vector (retrieve.search, in two halves).
    question_vector = embed_question(question)
    embedding_ms = ms_since(started)
    search_started = time.perf_counter()
    all_texts, all_ids, all_distances, all_metas = search_by_vector(collection, question_vector, TOP_K)
    search_ms = ms_since(search_started)
    # The one relevance filter. Each chunk that passes keeps what the audit row needs to find its exact text again.
    chunks = [{"chunk_id": chunk_id, "source": meta["source"], "content_hash": meta["content_hash"],
               "distance": distance, "text": text}
              for text, chunk_id, distance, meta in zip(all_texts, all_ids, all_distances, all_metas)
              if distance < RELEVANCE_CUTOFF]
    # Milliseconds per step. A step that didn't run stays None: 0 would claim it took no time at all.
    timings = {"retrieval": ms_since(started), "governance": None, "conflicts": None, "generation": None,
               "audit_write": None, "total": None}

    if chunks:
        # One query, for the documents these chunks come from: each named once, in the order retrieved.
        governance_started = time.perf_counter()
        states = read_governance(list(dict.fromkeys(chunk["source"] for chunk in chunks)))
        timings["governance"] = ms_since(governance_started)
        chunks = governed_chunks(chunks, states)

    if chunks:  # checked again: every passing chunk may have come from a retired document
        # From P2.4, where these chunks' sources disagree: one more query, for their stored claims. Before the model,
        # as governance is read: if the claims can't be read, the question fails rather than claim that none disagree.
        conflicts_started = time.perf_counter()
        stored = read_chunk_obligations([chunk["chunk_id"] for chunk in chunks], EXTRACTOR_VERSION)
        conflicts = compare_obligations(chunk_claims(chunks, stored), states, today)
        timings["conflicts"] = ms_since(conflicts_started)
        warnings = source_warnings(chunks, today)
        # From P3.1 each chunk goes to the model with its document's standing as code decides it ("in_force",
        # "review_overdue" or "draft"), which the prompt gives in words: a document can't claim one of its own.
        sources = [(chunk["text"], governance_state(chunk, today)) for chunk in chunks]
        generation_started = time.perf_counter()
        reply = call_model(generate, client, question, sources)  # what the model said
        timings["generation"] = ms_since(generation_started)
        refused = is_refusal(reply)
        # What the user sees: a fixed sentence instead of the sentinel and whatever the model wrote around it.
        answer = REFUSAL_ANSWER if refused else reply
        tier, reason = classify(chunks, reply, today)
    else:
        conflicts = []
        warnings = []
        refused = True
        answer = NO_SOURCE_ANSWER
        tier, reason = "BRONZE", NO_RELEVANT_SOURCE

    # From the final ship, the heading each chunk starts with ("Art. 33 GDPR"; None without one), in the same order as
    # the sources, so the dashboard can show where each numbered source comes from. Read from the chunk's own text.
    headings = [chunk_heading(chunk["text"]) for chunk in chunks]
    # Each chunk the answer was drawn from, with enough to find its exact text again, the governance state its
    # document had when the tier was decided, and its heading.
    audit_chunks = [{"chunk_id": chunk["chunk_id"], "source": chunk["source"], "content_hash": chunk["content_hash"],
                     "distance": chunk["distance"], "approved": chunk["approved"], "review_date": chunk["review_date"],
                     "heading": heading}
                    for chunk, heading in zip(chunks, headings)]
    write_started = time.perf_counter()
    log_query_db(question, answer=answer, tier=tier, reason=reason, chunks=audit_chunks, warnings=warnings,
                 conflicts=conflicts)
    timings["audit_write"] = ms_since(write_started)
    timings["total"] = ms_since(started)
    # Never the question itself, nor a quote: either may hold personal data. Each topic's status only.
    statuses = {report["topic"]: report["status"] for report in conflicts}
    logger.info(f"answered: tier {tier}, refused {refused}, {len(chunks)} chunks, conflicts {statuses}, "
                f"timings_ms {timings}; retrieval: embedding the question {embedding_ms} ms, searching the index "
                f"{search_ms} ms")

    return {
        "question": question,
        "answer": answer,
        "tier": tier,
        "reason": reason,
        "conflicts": conflicts,
        "refused": refused,
        "warnings": warnings,
        "sources": [chunk["chunk_id"] for chunk in chunks],
        "distances": [chunk["distance"] for chunk in chunks],
        "headings": headings,  # from the final ship
        "timings_ms": timings,
    }
