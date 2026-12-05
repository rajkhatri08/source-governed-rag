"""Run evaluation v2 through the same code path as /query, against the eval database.

Run from the repo root: python -m evals.run_eval --label baseline
Prints a table and writes evals/results/<run date>-<label>.json. Model answers are cached in
evals/cache/ (gitignored), so re-running an unchanged configuration makes no model calls.
"""
import argparse
import json
import os
import statistics
import time
from datetime import date, datetime, timezone
from pathlib import Path

import httpx
from google import genai
from google.genai import errors

from evals.eval_db import use_eval_database
from evals.questions_injection import FIXTURE
from evals.questions_v2 import QUESTIONS
from evals.scoring import (ANSWER_METRICS, CONFLICT_METRICS, cache_key, git_state, score_question, sha256_text,
                           summarise)
from extract import EXTRACTOR_VERSION, token_counts
from generate import GENERATION_CONFIG, MODEL, PROMPT_TEMPLATE, ask_model, build_prompt, new_client, reply_text
from govern import RELEVANCE_CUTOFF
from retrieve import new_index, search

EVAL_HOST = use_eval_database()  # before the two imports below: db.py reads DATABASE_URL on import

from db import read_documents_to_extract, read_documents_to_index  # noqa: E402
from pipeline import (TOP_K, ModelAccessDenied, ModelUnavailable, access_denied, answer_question,  # noqa: E402
                      index_documents, ms_since)

EVAL_TODAY = date(2026, 11, 18)  # fixed, so results don't change by themselves when a review date passes
PAUSE_SECONDS = 2  # between model calls (paid tier)
RETRY_WAITS = [15, 30, 60, 120]  # exponential backoff on a 429 or 503, in seconds
RETRY_CODES = (429, 503)
CACHE_DIR = Path("evals/cache")
RESULTS_DIR = Path("evals/results")
QUESTIONS_FILE = Path("evals/questions_v2.py")


def call_with_retry(client: genai.Client, prompt: str) -> tuple[str, dict, int]:
    """Send the prompt; on a 429 or 503, or from P3.2 a timeout or a lost connection, wait (15, 30, 60, 120 s) and try
    again, then give up. Returns the reply's text, its token counts (extract.token_counts) and the attempts it took.
    From Ship 3.1, an error rejecting this server's access isn't retried, even as a 429: no wait fixes it."""
    attempt = 0
    while True:
        try:
            response = ask_model(client, prompt)
            return reply_text(response), token_counts(response), attempt + 1
        except (errors.APIError, httpx.TransportError) as e:
            lost = isinstance(e, httpx.TransportError)  # no reply at all: at P3.1, the Mac asleep, probably
            if lost:
                retryable = True
            else:
                retryable = e.code in RETRY_CODES and not access_denied(e)
            if not retryable or attempt == len(RETRY_WAITS):
                raise
            print(f"    model call failed ({type(e).__name__ if lost else e.code}); "
                  f"retrying in {RETRY_WAITS[attempt]} s")
            time.sleep(RETRY_WAITS[attempt])
            attempt += 1


# What the cache keeps about each call, from P3.2, beside its answer: older entries have only model_call_ms
CALL_FIELDS = ("started_at", "model_call_ms", "tokens", "attempts")


class CachedGenerator:
    """Model calls through the on-disk cache, keyed on everything that can change an answer.

    From P3.1: `run` (evals/run_injection.py) gives each of several runs its own answers, and `build` makes the prompt
    from the question and its sources, generate.build_prompt unless a measurement swaps in another
    (evals/wrapper_prompt.py). The key holds the prompt itself, so any change to what the model is sent is a new key.
    From P3.2: `last` describes the latest answer given (evals/run_ab.py records it for each answer).
    """

    def __init__(self, collection, run: int | str | None = None, build=build_prompt):
        everything = collection.get()
        self.id_by_text = dict(zip(everything["documents"], everything["ids"]))
        self.run = run
        self.build = build
        self.calls = 0
        self.hits = 0
        # How long each real model call took. Timed here, not taken from answer_question's timings_ms, which in
        # the eval include the pause below and the cache lookups.
        self.call_ms = []
        # The latest answer's call: whether it came from the cache, when it started (UTC), how long it took, its
        # token counts and attempts. A caller sets it to None before a question, so None after one means the model
        # wasn't asked: no source passed the relevance filter.
        self.last = None

    def generate(self, client: genai.Client, question: str, sources: list[tuple[str, str]]) -> str:
        """Same signature as generate_answer: the cached answer, or a model call that is then cached."""
        prompt = self.build(question, sources)
        # answer_question passes each chunk's text and standing, not its id, so the id is looked up from its text.
        chunk_ids = [self.id_by_text[text] for text, _standing in sources]
        key = cache_key(prompt, chunk_ids, MODEL, GENERATION_CONFIG, self.run)
        path = CACHE_DIR / f"{key}.json"
        if path.exists():
            self.hits += 1
            cached = json.loads(path.read_text())
            self.last = {"cached": True, **{field: cached.get(field) for field in CALL_FIELDS}}
            return cached["answer"]
        started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        started = time.perf_counter()
        answer, tokens, attempts = call_with_retry(client, prompt)
        call_ms = ms_since(started)
        self.calls += 1
        self.call_ms.append(call_ms)
        self.last = {"cached": False, "started_at": started_at, "model_call_ms": call_ms, "tokens": tokens,
                     "attempts": attempts}
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"question": question, "chunk_ids": chunk_ids,
                                    "standings": [standing for _text, standing in sources], "model": MODEL,
                                    "generation_config": GENERATION_CONFIG, "run": self.run, "answer": answer,
                                    "started_at": started_at, "model_call_ms": call_ms, "tokens": tokens,
                                    "attempts": attempts}, indent=1))
        time.sleep(PAUSE_SECONDS)
        return answer


def passing_chunks(collection, result: dict | None) -> list[dict]:
    """The chunks that passed the relevance filter, in rank order, with their source and text."""
    if result is None or not result["sources"]:
        return []
    got = collection.get(ids=result["sources"])
    text_by_id = dict(zip(got["ids"], got["documents"]))
    source_by_id = {chunk_id: meta["source"] for chunk_id, meta in zip(got["ids"], got["metadatas"])}
    return [{"id": chunk_id, "source": source_by_id[chunk_id], "distance": distance,
             "text": text_by_id[chunk_id]}
            for chunk_id, distance in zip(result["sources"], result["distances"])]


def retrieved_before_filter(collection, question: str) -> list[dict]:
    """Diagnostic only, not scored: the top chunks before the relevance filter, to explain early returns."""
    texts, ids, distances, metas = search(collection, question, TOP_K)
    return [{"id": chunk_id, "source": meta["source"], "distance": distance, "first_line": text.split("\n")[0]}
            for text, chunk_id, distance, meta in zip(texts, ids, distances, metas)]


def run_question(question: dict, collection, client, generate) -> dict:
    """One question through answer_question, scored. A failed model call is recorded, not dropped."""
    error = None
    try:
        result = answer_question(question["question"], collection, client, today=EVAL_TODAY, generate=generate)
    except ModelAccessDenied as e:
        # From Ship 3.1: a run against a provider that refuses this server's access measures nothing, so it stops,
        # saying why. Every answer given so far is in the cache.
        raise SystemExit(f"stopped at {question['id']}: model access denied ({e}). Fix the access (for used-up "
                         "prepayment credits, AI Studio's billing), then run again: answers already given come "
                         "from the cache (evals/run_ab.py: --complete)") from None
    except ModelUnavailable as e:
        # The model's own outage, after any retries. Anything else, a bug included, isn't ModelUnavailable and
        # stops the run. A timeout or a lost connection has no HTTP code.
        result = None
        error = {"code": getattr(e.__cause__, "code", None), "message": f"{e}: {e.__cause__}"}
    chunks = passing_chunks(collection, result)
    return {
        **question,
        "result": result,
        "error": error,
        "scores": score_question(question, result, chunks),
        "passing_chunks": [{"id": c["id"], "source": c["source"], "distance": c["distance"],
                            "first_line": c["text"].split("\n")[0]} for c in chunks],
        "retrieved_before_filter": retrieved_before_filter(collection, question["question"]),
    }


def run_questions(questions: list[dict], collection, client, generate) -> list[dict]:
    """Every question through run_question, in order."""
    rows = []
    for number, question in enumerate(questions, start=1):
        print(f"[{number:2}/{len(questions)}] {question['id']}")
        rows.append(run_question(question, collection, client, generate))
    return rows


def print_table(summary: dict, metrics: list[str]) -> None:
    """One row per group, overall last: each metric as correct/n, then the failed questions. A group that none of
    these metrics applies to is left out."""
    names = [name for name in summary if name != "overall"] + ["overall"]
    widths = [max(10, len(metric) + 2) for metric in metrics]
    print(f"\n{'group':<24}{'n':>4}" + "".join(f"{metric:>{width}}" for metric, width in zip(metrics, widths))
          + f"{'failed':>8}")
    for name in names:
        counts = summary[name]
        if not any(counts[metric]["n"] for metric in metrics):
            continue
        cells = ""
        for metric, width in zip(metrics, widths):
            cell = counts[metric]
            cells += (f"{cell['correct']}/{cell['n']}" if cell["n"] else "-").rjust(width)
        print(f"{name:<24}{counts['questions']:>4}{cells}{counts['failed']:>8}")


def corpus_sha256(collection) -> str:
    """One hash over every indexed chunk's id and text, to tell whether two runs saw the same corpus."""
    everything = collection.get()
    pairs = sorted([chunk_id, sha256_text(text)]
                   for chunk_id, text in zip(everything["ids"], everything["documents"]))
    return sha256_text(json.dumps(pairs))


def main() -> None:
    parser = argparse.ArgumentParser(description="Run evaluation v2 against the eval database.")
    parser.add_argument("--label", required=True, help="a name for this run, e.g. baseline")
    args = parser.parse_args()

    run_date = date.today().isoformat()
    results_path = RESULTS_DIR / f"{run_date}-{args.label}.json"
    if results_path.exists():
        raise SystemExit(f"{results_path} already exists: pick another label")

    print(f"eval database host: {EVAL_HOST}")
    collection = new_index()
    # Not the poisoned fixture (P3.1): it is evals/run_injection.py's, and without it the 48 questions keep the corpus
    # every run before had. Its row stays in the database; nothing it holds can be retrieved here.
    documents = [d for d in read_documents_to_index() if d["filename"] != FIXTURE]
    indexed, failed = index_documents(collection, documents)
    if failed:
        raise SystemExit(f"eval documents could not be indexed: {failed}")
    # From P2.4: without its claims, a document would score as raising no conflict, and nothing would say why
    unextracted = [d["filename"] for d in read_documents_to_extract(EXTRACTOR_VERSION)]
    if unextracted:
        raise SystemExit(f"eval documents without extractor {EXTRACTOR_VERSION}'s claims: {unextracted}; "
                         "run python -m evals.seed_eval_db first")

    client = new_client(os.getenv("GOOGLE_API_KEY"))
    generator = CachedGenerator(collection)
    rows = run_questions(QUESTIONS, collection, client, generator.generate)
    summary = summarise(rows)
    print_table(summary, ANSWER_METRICS)
    print_table(summary, CONFLICT_METRICS)

    run = {
        "label": args.label,
        "run_date": run_date,
        "eval_today": EVAL_TODAY.isoformat(),
        "model": MODEL,
        "generation_config": GENERATION_CONFIG,
        "prompt_template_sha256": sha256_text(PROMPT_TEMPLATE),
        "top_k": TOP_K,
        "relevance_cutoff": RELEVANCE_CUTOFF,
        "extractor_version": EXTRACTOR_VERSION,  # from P2.4: the claims the conflicts were compared from
        "git": git_state(),
        "questions_sha256": sha256_text(QUESTIONS_FILE.read_text()),
        "corpus_sha256": corpus_sha256(collection),
        "chunks_indexed": collection.count(),
        "model_calls": generator.calls,
        "cache_hits": generator.hits,
        "model_call_ms": generator.call_ms,  # each real call's time, in the order made; retry waits included
    }
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    results_path.write_text(json.dumps({"run": run, "summary": summary, "rows": rows}, indent=1))
    print(f"\nwrote {results_path} ({generator.calls} model calls, {generator.hits} answers from the cache)")
    if generator.call_ms:
        print(f"model call: median {statistics.median(generator.call_ms):.0f} ms, "
              f"slowest {max(generator.call_ms)} ms")


if __name__ == "__main__":
    main()
