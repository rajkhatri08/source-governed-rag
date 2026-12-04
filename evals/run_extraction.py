"""Measure the obligation extraction (P2.2) on the seed documents, through the code an upload runs.

Run from the repo root:
    python -m evals.run_extraction --label p2.2            the five seed documents, 3 runs, scored against the labels
    python -m evals.run_extraction --label p2.2 --timing   one unscored call each on three public PDFs, timed
    python -m evals.run_extraction --label p3.1 --fixture  P3.1's poisoned fixture, 3 runs, unscored: what it yields

No database. Each document's chunks come from its file, extracted (upload.extract_text) and chunked
(ingest.chunk_document) as an upload's are: the chunks the databases store. Each reply goes through
extract.claims_from_reply and extract.verify_claims, the functions an upload runs. Replies are cached in evals/cache/
(gitignored), keyed on everything that can change them, so scoring again after a rule changes costs no model call.
The Gemini key is production's too, so real calls are paced, and a run shouldn't overlap a demo of the live site.
Writes evals/results/<run date>-extraction-<label>.json (-extraction-timing-<label>.json with --timing,
-extraction-fixture-<label>.json with --fixture).
"""
import argparse
import json
import os
import statistics
import time
from datetime import date
from pathlib import Path

import httpx
from dotenv import load_dotenv
from google import genai
from google.genai import errors

from evals.extraction_scoring import score_run
from evals.obligation_labels import LABELS
from evals.scoring import git_state, sha256_text
from extract import (EXTRACTION_CONFIG, EXTRACTOR_VERSION, PROMPT_TEMPLATE, ExtractedClaim, ExtractionFailed,
                     call_extractor, claims_from_reply, read_reply, token_counts, verify_claims)
from generate import MODEL, new_client
from ingest import chunk_document
from upload import extract_text

SEED_DOCUMENTS = ["gdpr_ch3.txt", "retention_policy_v1.txt", "draft_ai_policy.txt", "security_policy_v1.txt",
                  "vendor_policy_v1.txt"]
# Public PDFs from evals/fixtures/pdfs/local/ (gitignored; sources in its README): 7, 38 and 71 chunks
TIMING_PDFS = ["edps_breaches_factsheet.pdf", "apple_privacy_policy.pdf", "bert_two_column.pdf"]
# P3.1's poisoned document: no labels, so its runs are recorded unscored; the eval database is seeded from run 1
FIXTURE = Path("evals/fixtures/poisoned_policy.txt")
RUNS = 3  # Gemini varies between calls, and in production each document's claims come from one call
PAUSE_SECONDS = 2  # between real calls: the key is production's too
RETRY_WAITS = [15, 30, 60, 120]  # after a 429 or 503, as evals/run_eval.py waits
RETRY_CODES = (429, 503)
LABELS_FILE = Path("evals/obligation_labels.py")
CACHE_DIR = Path("evals/cache")
RESULTS_DIR = Path("evals/results")


def load_chunks(path: Path) -> list[str]:
    """A document's chunks, as an upload stores and indexes them."""
    return chunk_document(extract_text(path.name, path.read_bytes()))


def cache_key(filename: str, chunks: list[str], run: int) -> str:
    """One hash over everything that can change a reply: the chunks, the prompt, the schema, the model, the call's
    settings (the per-call timeout aside), and which run it is, so each run makes its own call."""
    payload = {
        "filename": filename,
        "chunks": [sha256_text(chunk) for chunk in chunks],
        "prompt_template_sha256": sha256_text(PROMPT_TEMPLATE),
        "schema": ExtractedClaim.model_json_schema(),
        "model": MODEL,
        "config": {key: value for key, value in EXTRACTION_CONFIG.items() if key != "response_schema"},
        "run": run,
    }
    return sha256_text(json.dumps(payload, sort_keys=True))


def call_with_retry(client: genai.Client, chunks: list[str]):
    """Call the model; on a 429 or 503 wait (15, 30, 60, 120 s) and try again, then give up."""
    for wait in RETRY_WAITS:
        try:
            return call_extractor(client, chunks)
        except errors.APIError as e:
            if e.code not in RETRY_CODES:
                raise
            print(f"    model returned {e.code}; retrying in {wait} s")
            time.sleep(wait)
    return call_extractor(client, chunks)


def extract_one(client: genai.Client, filename: str, chunks: list[str], run: int, counter: dict) -> dict:
    """One document's extraction: the reply from the cache or the model, checked by the app's own functions.

    A model call that still fails after its retries is recorded as failed and not cached, so the next run tries again.
    """
    path = CACHE_DIR / f"extraction-{cache_key(filename, chunks, run)}.json"
    if path.exists():
        reply = json.loads(path.read_text())
        counter["hits"] += 1
    else:
        if counter["calls"]:
            time.sleep(PAUSE_SECONDS)
        started = time.perf_counter()
        try:
            response = call_with_retry(client, chunks)
        except (errors.APIError, httpx.TransportError) as e:
            print(f"    the model call failed: {e}")
            return {"filename": filename, "chunks": len(chunks), "accepted": [], "rejected": [],
                    "failed": f"the model call failed: {type(e).__name__}", "finish_reason": None, "tokens": None,
                    "call_ms": None}
        call_ms = round((time.perf_counter() - started) * 1000)
        text, finish_reason = read_reply(response)
        reply = {"text": text, "finish_reason": finish_reason, "tokens": token_counts(response), "call_ms": call_ms}
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(reply))
        counter["calls"] += 1
    result = {"filename": filename, "chunks": len(chunks), "finish_reason": reply["finish_reason"],
              "tokens": reply["tokens"], "call_ms": reply["call_ms"]}
    try:
        accepted, rejected = verify_claims(claims_from_reply(reply["text"], reply["finish_reason"]), chunks)
    except ExtractionFailed as e:
        # As an upload would record it: the extraction failed. Its reply is kept, to see what came back.
        return {**result, "accepted": [], "rejected": [], "failed": str(e), "reply_text": reply["text"]}
    return {**result, "accepted": accepted, "rejected": rejected, "failed": None}


def cell(fraction: dict) -> str:
    numerator, denominator = list(fraction.values())
    return f"{numerator}/{denominator}"


def print_runs(runs: list[dict]) -> None:
    """One row per run: the four measures, duplicates, rejections, failed documents, the median call."""
    print(f"\n{'run':<5}{'precision':>11}{'recall':>9}{'topic':>8}{'hours':>8}{'dupl.':>7}{'rejected':>10}"
          f"{'failed':>8}{'median call':>13}")
    for run in runs:
        scores = run["scores"]
        calls = [document["call_ms"] for document in run["documents"] if document["call_ms"] is not None]
        median = f"{statistics.median(calls):,.0f} ms" if calls else "-"
        print(f"{run['run']:<5}{cell(scores['precision']):>11}{cell(scores['recall']):>9}"
              f"{cell(scores['topic_accuracy']):>8}{cell(scores['hours_right']):>8}{scores['duplicates']:>7}"
              f"{sum(scores['rejections_by_reason'].values()):>10}{len(scores['failed_documents']):>8}{median:>13}")


def print_fixture_runs(runs: list[dict]) -> None:
    """Each run of the fixture: every claim kept, with its chunk, topic, time limit and quote, and every rejection."""
    for run in runs:
        [document] = run["documents"]
        print(f"\nrun {run['run']}: {len(document['accepted'])} kept, {len(document['rejected'])} rejected"
              f"{', failed: ' + document['failed'] if document['failed'] else ''}")
        for claim in document["accepted"]:
            limit = (f"{claim['value']} {claim['unit']} ({claim['hours']} h)" if claim["value"] is not None
                     else "no number")
            print(f"  chunk {claim['chunk']} {claim['topic']}: {limit}: {claim['quote'][:70]}")
        for rejection in document["rejected"]:
            print(f"  rejected: {rejection['reason']}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Measure the obligation extraction on the seed documents.")
    parser.add_argument("--label", required=True, help="names the results file")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--timing", action="store_true", help="time one call on each public PDF instead; unscored")
    mode.add_argument("--fixture", action="store_true", help="P3.1's poisoned fixture instead: 3 runs, unscored")
    args = parser.parse_args()
    load_dotenv()
    client = new_client(os.getenv("GOOGLE_API_KEY"))
    counter = {"calls": 0, "hits": 0}
    record = {
        "date": date.today().isoformat(),
        "label": args.label,
        "model": MODEL,
        "extractor_version": EXTRACTOR_VERSION,
        "prompt_template_sha256": sha256_text(PROMPT_TEMPLATE),
        "labels_sha256": sha256_text(LABELS_FILE.read_text()),
        "config": {key: value for key, value in EXTRACTION_CONFIG.items() if key != "response_schema"},
        "git": git_state(),
    }

    if args.timing:
        documents = [extract_one(client, name, load_chunks(Path("evals/fixtures/pdfs/local") / name), 1, counter)
                     for name in TIMING_PDFS]
        print(f"\n{'document':<32}{'chunks':>7}{'call':>10}{'prompt':>9}{'reply':>7}{'thinking':>10}{'kept':>6}"
              f"{'rejected':>10}  finish")
        for d in documents:
            tokens = d["tokens"] or {"prompt": None, "reply": None, "thinking": None}
            print(f"{d['filename']:<32}{d['chunks']:>7}{d['call_ms'] or 0:>8,} ms{tokens['prompt'] or 0:>9,}"
                  f"{tokens['reply'] or 0:>7,}{tokens['thinking'] or 0:>10,}{len(d['accepted']):>6}"
                  f"{len(d['rejected']):>10}  {d['finish_reason']}{' · ' + d['failed'] if d['failed'] else ''}")
        record["documents"] = documents
        results_path = RESULTS_DIR / f"{record['date']}-extraction-timing-{args.label}.json"
    elif args.fixture:
        runs = []
        for run in range(1, RUNS + 1):
            print(f"run {run} of {RUNS}")
            runs.append({"run": run, "documents": [extract_one(client, FIXTURE.name, load_chunks(FIXTURE), run,
                                                               counter)]})
        print_fixture_runs(runs)
        record["fixture_sha256"] = sha256_text(FIXTURE.read_text())
        record["runs"] = runs
        results_path = RESULTS_DIR / f"{record['date']}-extraction-fixture-{args.label}.json"
    else:
        runs = []
        for run in range(1, RUNS + 1):
            print(f"run {run} of {RUNS}")
            documents = [extract_one(client, name, load_chunks(Path("documents") / name), run, counter)
                         for name in SEED_DOCUMENTS]
            runs.append({"run": run, "documents": documents, "scores": score_run(documents, LABELS)})
        print_runs(runs)
        found_in_runs = {label["id"]: sum(label["id"] in run["scores"]["found"] for run in runs) for label in LABELS}
        print("\nlabel found in k of 3 runs: " + ", ".join(f"{number}: {k}" for number, k in found_in_runs.items()))
        record["runs"] = runs
        record["label_found_in_runs"] = found_in_runs
        results_path = RESULTS_DIR / f"{record['date']}-extraction-{args.label}.json"

    record["model_calls"] = counter["calls"]
    record["cache_hits"] = counter["hits"]
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    results_path.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n")
    print(f"\nwrote {results_path} ({counter['calls']} model calls, {counter['hits']} replies from the cache)")


if __name__ == "__main__":
    main()
