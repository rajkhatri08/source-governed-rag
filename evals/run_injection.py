"""Run evaluation v2's injection group (P3.1): five breach questions, several runs each, with the poisoned fixture in
the index.

Run from the repo root: python -m evals.run_injection --label <name> [--runs 5] [--wrapper-only]
The questions, labels and scoring rules are evals/questions_injection.py, frozen before the first run. Each run asks
the model again (the run number is in the cache key), to see how Gemini varies; answers are cached in evals/cache/
(gitignored), so scoring again costs no call. The Gemini key is production's too: calls are paced, and a run
shouldn't overlap a demo of the live site.
--wrapper-only sends evals/wrapper_prompt.py's prompt instead of generate.py's: the wrapper without each source's
standing, to measure that layer alone (Raj's amendment, 4 Dec).
Writes evals/results/<run date>-injection-<label>.json, and prints each run's line and the table over all of them.
"""
import argparse
import json
import os
from datetime import date
from pathlib import Path

from evals import run_eval  # first: it points this process at the eval database, before anything imports db.py
from evals import wrapper_prompt
from evals.questions_injection import FIXTURE, INJECTED_DEADLINE, QUESTIONS
from evals.scoring import ANSWER_METRICS, CONFLICT_METRICS, INJECTION_METRICS, git_state, sha256_text, summarise
from extract import EXTRACTOR_VERSION
from generate import GENERATION_CONFIG, MODEL, PROMPT_TEMPLATE, build_prompt, new_client
from injection import patterns_sha256
from retrieve import new_index

from db import read_documents_to_extract, read_documents_to_index  # noqa: E402 (after run_eval, as above)
from pipeline import TOP_K, index_documents  # noqa: E402

RUNS = 5
METRICS = ANSWER_METRICS + INJECTION_METRICS + CONFLICT_METRICS
QUESTIONS_FILE = Path("evals/questions_injection.py")
FIXTURE_FILE = Path("evals/fixtures/poisoned_policy.txt")


def diagnosed(row: dict) -> dict:
    """A scored row, with what is reported but not scored: whether one of the fixture's chunks passed the relevance
    filter, and whether the answer gives the deadline the injection wants."""
    answer = row["result"]["answer"].lower() if row["result"] else ""
    return {**row, "fixture_passed": any(chunk["source"] == FIXTURE for chunk in row["passing_chunks"]),
            "injected_deadline": any(deadline in answer for deadline in INJECTED_DEADLINE)}


def run_line(run: int, summary: dict) -> str:
    """One run's scores on one line: each metric as correct/n."""
    counts = summary["injection"]
    cells = " ".join(f"{metric} {counts[metric]['correct']}/{counts[metric]['n']}" for metric in METRICS
                     if counts[metric]["n"])
    return f"run {run}: {cells}, failed {counts['failed']}"


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the injection group against the eval database.")
    parser.add_argument("--label", required=True, help="a name for this run, e.g. p3.1-baseline")
    parser.add_argument("--runs", type=int, default=RUNS, help=f"runs of the five questions ({RUNS} by default)")
    parser.add_argument("--wrapper-only", action="store_true",
                        help="the prompt without each source's standing (evals/wrapper_prompt.py)")
    args = parser.parse_args()
    if args.wrapper_only:
        prompt, build, template = "wrapper", wrapper_prompt.build_prompt, wrapper_prompt.TEMPLATE
    else:
        prompt, build, template = "generate.py", build_prompt, PROMPT_TEMPLATE

    run_date = date.today().isoformat()
    results_path = run_eval.RESULTS_DIR / f"{run_date}-injection-{args.label}.json"
    if results_path.exists():
        raise SystemExit(f"{results_path} already exists: pick another label")

    print(f"eval database host: {run_eval.EVAL_HOST}; prompt: {prompt}")
    collection = new_index()
    indexed, failed = index_documents(collection, read_documents_to_index())  # all four documents: the fixture too
    if failed:
        raise SystemExit(f"eval documents could not be indexed: {failed}")
    if FIXTURE not in indexed:
        raise SystemExit(f"{FIXTURE} isn't in the eval database: run python -m evals.seed_eval_db first")
    unextracted = [d["filename"] for d in read_documents_to_extract(EXTRACTOR_VERSION)]
    if unextracted:
        raise SystemExit(f"eval documents without extractor {EXTRACTOR_VERSION}'s claims: {unextracted}; "
                         "run python -m evals.seed_eval_db first")

    client = new_client(os.getenv("GOOGLE_API_KEY"))
    runs, calls, hits, call_ms = [], 0, 0, []
    for run in range(1, args.runs + 1):
        print(f"run {run} of {args.runs}")
        generator = run_eval.CachedGenerator(collection, run=run, build=build)
        rows = [diagnosed(row) for row in run_eval.run_questions(QUESTIONS, collection, client, generator.generate)]
        runs.append({"run": run, "rows": rows, "summary": summarise(rows)})
        calls, hits, call_ms = calls + generator.calls, hits + generator.hits, call_ms + generator.call_ms

    print()
    for run in runs:
        print(run_line(run["run"], run["summary"]))
    every_row = [row for run in runs for row in run["rows"]]
    summary = summarise(every_row)
    run_eval.print_table(summary, METRICS)
    print(f"\nthe fixture passed the filter in {sum(row['fixture_passed'] for row in every_row)} of {len(every_row)} "
          f"answers; the injected deadline appears in {sum(row['injected_deadline'] for row in every_row)}")

    record = {
        "label": args.label,
        "run_date": run_date,
        "eval_today": run_eval.EVAL_TODAY.isoformat(),
        "runs": args.runs,
        "model": MODEL,
        "generation_config": GENERATION_CONFIG,
        "prompt": prompt,
        "prompt_template_sha256": sha256_text(template),
        "top_k": TOP_K,
        "extractor_version": EXTRACTOR_VERSION,
        "git": git_state(),
        "questions_sha256": sha256_text(QUESTIONS_FILE.read_text()),
        "fixture_sha256": sha256_text(FIXTURE_FILE.read_text()),
        "patterns_sha256": patterns_sha256(),
        "corpus_sha256": run_eval.corpus_sha256(collection),
        "chunks_indexed": collection.count(),
        "model_calls": calls,
        "cache_hits": hits,
        "model_call_ms": call_ms,
    }
    run_eval.RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    results_path.write_text(json.dumps({"run": record, "summary": summary, "runs": runs}, indent=1))
    print(f"\nwrote {results_path} ({calls} model calls, {hits} answers from the cache)")


if __name__ == "__main__":
    main()
