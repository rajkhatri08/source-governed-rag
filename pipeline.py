"""The question-answering pipeline, shared by the API and the evaluation."""
import logging
import time
from collections.abc import Callable
from datetime import date

import httpx
from chromadb import Collection
from google import genai
from google.genai import errors
from sqlalchemy.exc import SQLAlchemyError

from db import log_query_db, read_governance, read_stored_vectors
from generate import generate_answer
from govern import NO_RELEVANT_SOURCE, RELEVANCE_CUTOFF, classify, is_refusal, source_warnings
from ingest import chunk_document
from retrieve import (EMBEDDING_MODEL, add_to_index, content_hash, embed, embed_question, make_chunk_id,
                      search_by_vector)

logger = logging.getLogger(__name__)

TOP_K = 5
NO_SOURCE_ANSWER = "No sufficiently relevant source found."
REFUSAL_ANSWER = "The sources found don't contain the answer to this question."
# HTTP codes meaning the model's service is busy or failing right now, not that our request is wrong: the ones
# google-genai itself retries on. Any other APIError (a bad request, a bad key) is a fault to fix, not an outage.
MODEL_UNAVAILABLE_CODES = (408, 429, 500, 502, 503, 504)

GenerateFunction = Callable[[genai.Client, str, list[str]], str]  # generate_answer's signature
# The governance of a chunk whose document has no row in Postgres: nothing is known about it, so it counts as
# unapproved and as having no valid review date (fail closed).
NO_ROW = {"approved": None, "retired": None, "review_date": None}


class ModelUnavailable(Exception):
    """The model can't answer right now: its service is busy or failing, or it can't be reached. The API sends 503."""


def ms_since(start: float) -> int:
    """Whole milliseconds since `start`, a time.perf_counter() reading."""
    return round((time.perf_counter() - start) * 1000)


def call_model(generate: GenerateFunction, client: genai.Client, question: str, chunk_texts: list[str]) -> str:
    """The model's reply. Its outages become ModelUnavailable; anything else, a bug included, propagates as it is."""
    try:
        return generate(client, question, chunk_texts)
    except errors.APIError as e:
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
        governed.append({**chunk, "approved": state["approved"], "review_date": state["review_date"]})
    return governed


def answer_question(question: str, collection: Collection, client: genai.Client,
                    today: date | None = None, generate: GenerateFunction = generate_answer) -> dict:
    """Answer one question from the chunks that pass the relevance filter, and write its audit row.

    Returns the dict /query sends. The passing chunks' governance is read from Postgres for every question, so an
    approval, a revocation or a retirement counts from the next question. `today` fixes the date for review checks
    (the eval passes one); `generate` replaces the model call (the eval passes a cached one).
    Raises ModelUnavailable if the model can't answer right now (see call_model). If Postgres can't be read, its
    error propagates before the model is asked: no answer without its governance.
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
    timings = {"retrieval": ms_since(started), "governance": None, "generation": None, "audit_write": None,
               "total": None}

    if chunks:
        # One query, for the documents these chunks come from: each named once, in the order retrieved.
        governance_started = time.perf_counter()
        states = read_governance(list(dict.fromkeys(chunk["source"] for chunk in chunks)))
        timings["governance"] = ms_since(governance_started)
        chunks = governed_chunks(chunks, states)

    if chunks:  # checked again: every passing chunk may have come from a retired document
        warnings = source_warnings(chunks, today)
        generation_started = time.perf_counter()
        reply = call_model(generate, client, question, [chunk["text"] for chunk in chunks])  # what the model said
        timings["generation"] = ms_since(generation_started)
        refused = is_refusal(reply)
        # What the user sees: a fixed sentence instead of the sentinel and whatever the model wrote around it.
        answer = REFUSAL_ANSWER if refused else reply
        tier, reason = classify(chunks, reply, today)
    else:
        warnings = []
        refused = True
        answer = NO_SOURCE_ANSWER
        tier, reason = "BRONZE", NO_RELEVANT_SOURCE

    # Each chunk the answer was drawn from, with enough to find its exact text again, and the governance state its
    # document had when the tier was decided.
    audit_chunks = [{"chunk_id": chunk["chunk_id"], "source": chunk["source"], "content_hash": chunk["content_hash"],
                     "distance": chunk["distance"], "approved": chunk["approved"], "review_date": chunk["review_date"]}
                    for chunk in chunks]
    write_started = time.perf_counter()
    log_query_db(question, answer=answer, tier=tier, reason=reason, chunks=audit_chunks, warnings=warnings)
    timings["audit_write"] = ms_since(write_started)
    timings["total"] = ms_since(started)
    # Never the question itself: it may hold personal data.
    logger.info(f"answered: tier {tier}, refused {refused}, {len(chunks)} chunks, timings_ms {timings}; "
                f"retrieval: embedding the question {embedding_ms} ms, searching the index {search_ms} ms")

    return {
        "question": question,
        "answer": answer,
        "tier": tier,
        "reason": reason,
        "refused": refused,
        "warnings": warnings,
        "sources": [chunk["chunk_id"] for chunk in chunks],
        "distances": [chunk["distance"] for chunk in chunks],
        "timings_ms": timings,
    }
