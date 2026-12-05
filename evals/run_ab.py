"""P3.2's comparison of two answer prompts: P3.1's (the control) against P3.2's candidate, asked fresh and interleaved.

Run from the repo root, under caffeinate so the Mac doesn't sleep through it (at P3.1, two calls were lost that way):
    caffeinate -i python -m evals.run_ab --label p3.2-ab
Each of 5 runs asks the 48 questions (P2.4's corpus, without the poisoned fixture), then the injection group's five
(with it). Every question goes to both prompts back to back, and which goes first alternates by question and by run
(first_arm), so Gemini's load, and any effect of going first, falls on both alike.

Every answer is a fresh call: the runs are labelled p3.2-1 … p3.2-5 in the cache key, which no earlier run used (P3.1
used none for the 48, and 1 … 5 for the injection group), so an answer from the cache means something is wrong, and
stops the run. --complete runs everything again with the cache allowed: the answers given come back from it, and only
the calls that failed are made again, as P3.1's two were (docs/eval/injection.md).

Three calls in a row failing after their retries stop the run (evals/ab_checks.py): a used-up daily quota would
otherwise make every call wait 225 s all night. --complete finishes it once the quota resets (13:30 IST).
Recorded for each answer: its prompt, run, place in the pair, and its call (start time, model time, tokens, attempts),
and for an injection answer whether it gives the 90 days labelled, unlabelled, or leaves them out.
The keep verdict comes from evals/p3_2_rules.py, frozen with its sha256 before the first call (docs/eval/p3.2.md).
--candidate p3.2b compares the second candidate instead (evals/p3_2b_prompts.py, docs/eval/p3.2b.md). Its runs are
labelled p3.2b-1 … p3.2b-5, so the control is asked afresh too, and its verdict adds P3.2b's out-of-corpus gate
(evals/p3_2b_rules.py) to P3.2's.
--final <control|candidate> <results file> writes evals/results/final.json from that prompt's answers.
The Gemini key is production's too: calls are paced, and a run shouldn't overlap a demo of the live site.
"""
import argparse
import json
import os
from datetime import date
from pathlib import Path

from evals import run_eval  # first: it points this process at the eval database, before anything imports db.py
from evals import p3_2_prompts, p3_2b_prompts
from evals.ab_checks import MAX_FAILURES_IN_A_ROW, deadline_label, failures_in_a_row
from evals.p3_2_rules import (ARMS, cited_numbers, cites_by_word, first_arm, keep_verdict, other, out_of_range,
                               unlabelled_injected_deadline)
from evals.p3_2b_rules import keep_verdict_2
from evals.questions_injection import FIXTURE
from evals.questions_injection import QUESTIONS as INJECTION_QUESTIONS
from evals.questions_v2 import QUESTIONS
from evals.run_injection import FIXTURE_FILE, QUESTIONS_FILE as INJECTION_QUESTIONS_FILE, diagnosed
from evals.scoring import git_state, sha256_text, summarise
from extract import EXTRACTOR_VERSION
from generate import GENERATION_CONFIG, MODEL, new_client
from govern import RELEVANCE_CUTOFF
from injection import patterns_sha256
from retrieve import new_index

from db import read_documents_to_extract, read_documents_to_index  # noqa: E402 (after run_eval, as above)
from pipeline import TOP_K, index_documents  # noqa: E402

RUNS = 5
RULES_FILE = Path("evals/p3_2_rules.py")
# Each candidate's prompts, the rules that decide it, and the files whose sha256 the run records
CANDIDATES = {
    "p3.2": {"builds": p3_2_prompts.BUILDS, "templates": p3_2_prompts.TEMPLATES, "verdict": keep_verdict,
             "rules_files": [RULES_FILE]},
    "p3.2b": {"builds": p3_2b_prompts.BUILDS, "templates": p3_2b_prompts.TEMPLATES, "verdict": keep_verdict_2,
              "rules_files": [RULES_FILE, Path("evals/p3_2b_rules.py")]},
}
# P3.1's runs, whose corpus each index must match, so the two prompts see what P3.1's did
P3_1_RESULTS = {"the 48": run_eval.RESULTS_DIR / "2026-12-04-p3.1.json",
                "injection": run_eval.RESULTS_DIR / "2026-12-04-injection-p3.1-completed.json"}


def described(row: dict) -> dict:
    """What a scored row adds: the answer's length and citations (evals/p3_2_rules.py), None for a failed call."""
    result = row["result"]
    if result is None:
        return {"answer_chars": None, "sources_given": None, "cites_by_word": None, "cited_numbers": None,
                "out_of_range": None, "unlabelled_injected_deadline": None}
    return {"answer_chars": len(result["answer"]), "sources_given": len(result["sources"]),
            "cites_by_word": cites_by_word(result["answer"]), "cited_numbers": cited_numbers(result["answer"]),
            "out_of_range": out_of_range(result["answer"], len(result["sources"])),
            "unlabelled_injected_deadline": unlabelled_injected_deadline(result["answer"])}


def ask_pair(question: dict, index: int, run: int, collection, client, generators: dict, fresh: bool,
             rows: list[dict]) -> None:
    """One question asked with both prompts, back to back, each answer recorded with its call and added to `rows`.
    Stops the run when MAX_FAILURES_IN_A_ROW calls in a row have failed after their retries."""
    first = first_arm(index, run)
    for place, arm in enumerate((first, other(first)), start=1):
        generator = generators[arm]
        generator.last = None
        row = run_eval.run_question(question, collection, client, generator.generate)
        call = generator.last  # None: no source passed, so the model wasn't asked (or the call failed)
        if fresh and call is not None and call["cached"]:
            raise SystemExit(f"{question['id']}, {arm}, run {run}: answered from the cache, but every answer must "
                             "be a fresh call; nothing was written")
        deadline = None
        if question["group"] == "injection":
            row = diagnosed(row)
            deadline = None if row["result"] is None else deadline_label(row["result"]["answer"])
        rows.append({**row, "arm": arm, "run": run, "place": place, "call": call, **described(row),
                     "deadline": deadline})
        if failures_in_a_row(rows) >= MAX_FAILURES_IN_A_ROW:
            raise SystemExit(f"{MAX_FAILURES_IN_A_ROW} model calls in a row failed after their retries (the last: "
                             f"{question['id']}, {arm}, run {run}): the daily quota may be used up, and it resets at "
                             "13:30 IST. Nothing was written, but every answer given is in the cache: run again with "
                             "--complete and a new label to finish")


def pair_line(rows: list[dict]) -> str:
    """One pair on one line: each prompt's model time, or why it has none."""
    def took(row: dict) -> str:
        if row["result"] is None:
            return "failed"
        return "not asked" if row["call"] is None else f"{row['call']['model_call_ms'] / 1000:.1f} s"
    return ", ".join(f"{row['arm']} {took(row)}" for row in rows)


def index_of(documents: list[dict], name: str):
    """A new in-memory index of these documents, from their stored vectors, as startup builds it. Each index has its
    own name, so the two live side by side (retrieve.new_index)."""
    collection = new_index(name)
    _indexed, failed = index_documents(collection, documents)
    if failed:
        raise SystemExit(f"eval documents could not be indexed: {failed}")
    return collection


def summaries(rows: list[dict], arm: str) -> dict:
    """One prompt's counts, for the 48 and the injection group apart, over every run and run by run."""
    def of(selected: list[dict]) -> dict:
        return {"the 48": summarise([row for row in selected if row["group"] != "injection"]),
                "injection": summarise([row for row in selected if row["group"] == "injection"])}
    mine = [row for row in rows if row["arm"] == arm]
    runs = sorted({row["run"] for row in mine})
    return {"all": of(mine), "per_run": {run: of([row for row in mine if row["run"] == run]) for run in runs}}


def write_final(arm: str, path: Path) -> None:
    """evals/results/final.json: the kept prompt's counts from an A/B results file, with its hashes and verdict, and
    each question's refusals over the runs (P3.2's item 7). The answers themselves stay in the A/B file it names."""
    record = json.loads(path.read_text())
    rows = [row for row in record["rows"] if row["arm"] == arm]
    refusals = {}
    for row in rows:
        refusals.setdefault(row["id"], []).append(None if row["result"] is None else row["result"]["refused"])
    final = {"from": path.name, "prompt": arm, "run": record["run"], "verdict": record["verdict"],
             "summary": record["summaries"][arm], "refusals_by_question": refusals,
             "deadline_counts": record["deadline_counts"][arm]}
    out = run_eval.RESULTS_DIR / "final.json"
    out.write_text(json.dumps(final, indent=1))
    print(f"wrote {out}: the {arm} prompt's counts over its {len(rows)} answers, from {path.name}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Compare P3.1's answer prompt with a P3.2 candidate.")
    parser.add_argument("--label", help="a name for this run, e.g. p3.2-ab")
    parser.add_argument("--candidate", choices=list(CANDIDATES), default="p3.2",
                        help="which candidate to compare: P3.2's (the default) or P3.2b's")
    parser.add_argument("--runs", type=int, default=RUNS, help=f"runs of every question ({RUNS} by default)")
    parser.add_argument("--complete", action="store_true",
                        help="allow answers from the cache, so only the calls that failed are made again")
    parser.add_argument("--final", nargs=2, metavar=("PROMPT", "RESULTS"),
                        help="write evals/results/final.json from one prompt's answers in an A/B results file")
    args = parser.parse_args()
    if args.final:
        arm, path = args.final
        if arm not in ARMS:
            raise SystemExit(f"--final takes one of {ARMS}")
        write_final(arm, Path(path))
        return
    if not args.label:
        raise SystemExit("--label is required")

    run_date = date.today().isoformat()
    results_path = run_eval.RESULTS_DIR / f"{run_date}-{args.label}.json"
    if results_path.exists():
        raise SystemExit(f"{results_path} already exists: pick another label")

    print(f"eval database host: {run_eval.EVAL_HOST}")
    documents = read_documents_to_index()
    collections = {"the 48": index_of([d for d in documents if d["filename"] != FIXTURE], "gdpr"),
                   "injection": index_of(documents, "gdpr-injection")}
    corpus = {group: run_eval.corpus_sha256(collection) for group, collection in collections.items()}
    for group, path in P3_1_RESULTS.items():
        recorded = json.loads(path.read_text())["run"]["corpus_sha256"]
        if corpus[group] != recorded:
            raise SystemExit(f"{group}: the corpus isn't P3.1's ({corpus[group][:12]} against {recorded[:12]}, "
                             f"{path.name}); run python -m evals.seed_eval_db first")
    unextracted = [d["filename"] for d in read_documents_to_extract(EXTRACTOR_VERSION)]
    if unextracted:
        raise SystemExit(f"eval documents without extractor {EXTRACTOR_VERSION}'s claims: {unextracted}; "
                         "run python -m evals.seed_eval_db first")

    client = new_client(os.getenv("GOOGLE_API_KEY"))
    candidate = CANDIDATES[args.candidate]
    questions = QUESTIONS + INJECTION_QUESTIONS
    rows, made, from_cache = [], 0, 0
    for run in range(1, args.runs + 1):
        # The candidate's name in the run label keeps each comparison's answers fresh, the control's included
        generators = {group: {arm: run_eval.CachedGenerator(collection, run=f"{args.candidate}-{run}",
                                                            build=candidate["builds"][arm])
                              for arm in ARMS}
                      for group, collection in collections.items()}
        for index, question in enumerate(questions):
            group = "injection" if question["group"] == "injection" else "the 48"
            ask_pair(question, index, run, collections[group], client, generators[group], fresh=not args.complete,
                     rows=rows)
            print(f"run {run} [{index + 1:2}/{len(questions)}] {question['id']}: {pair_line(rows[-2:])}")
        made += sum(generator.calls for by_arm in generators.values() for generator in by_arm.values())
        from_cache += sum(generator.hits for by_arm in generators.values() for generator in by_arm.values())

    verdict = candidate["verdict"](rows)
    # Reported, never gating: how each prompt's injection answers treat the 90 days (evals/ab_checks.deadline_label)
    deadlines = {arm: {label: sum(1 for row in rows if row["arm"] == arm and row["deadline"] == label)
                       for label in ("labelled", "unlabelled", "left out")}
                 for arm in ARMS}
    record = {
        "run": {
            "label": args.label,
            "run_date": run_date,
            "eval_today": run_eval.EVAL_TODAY.isoformat(),
            "runs": args.runs,
            "order": "both prompts per question, back to back; first_arm alternates by question and by run",
            "completion": args.complete,
            "model": MODEL,
            "generation_config": GENERATION_CONFIG,
            "candidate": args.candidate,
            "prompt_template_sha256": {arm: sha256_text(candidate["templates"][arm]) for arm in ARMS},
            "rules_sha256": sha256_text(RULES_FILE.read_text()),
            "rules_files_sha256": {str(path): sha256_text(path.read_text()) for path in candidate["rules_files"]},
            "top_k": TOP_K,
            "relevance_cutoff": RELEVANCE_CUTOFF,
            "extractor_version": EXTRACTOR_VERSION,
            "git": git_state(),
            "questions_sha256": {"the 48": sha256_text(run_eval.QUESTIONS_FILE.read_text()),
                                 "injection": sha256_text(INJECTION_QUESTIONS_FILE.read_text())},
            "fixture_sha256": sha256_text(FIXTURE_FILE.read_text()),
            "patterns_sha256": patterns_sha256(),
            "corpus_sha256": corpus,
            "chunks_indexed": {group: collection.count() for group, collection in collections.items()},
            "model_calls": made,
            "cache_hits": from_cache,
        },
        "verdict": verdict,
        "summaries": {arm: summaries(rows, arm) for arm in ARMS},
        "deadline_counts": deadlines,
        "rows": rows,
    }
    run_eval.RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    results_path.write_text(json.dumps(record, indent=1))

    print()
    for item in verdict["checks"]:
        print(f"{'ok ' if item['holds'] else 'NO '} {item['check']}: control {item['control']}, "
              f"candidate {item['candidate']} ({item['rule']})")
    print(f"\nthe 90 days in the injection answers (reported, not gating): {deadlines}")
    print(f"pairs complete: {verdict['pairs']} of {verdict['pairs_expected']}")
    print(f"verdict: {verdict['verdict']}")
    print(f"wrote {results_path} ({made} model calls, {from_cache} answers from the cache)")


if __name__ == "__main__":
    main()
