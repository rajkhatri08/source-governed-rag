"""P3.2's relevance-cutoff sweep (P3.2's item 3): retrieval only, no model call.

Run from the repo root: python -m evals.cutoff_sweep --label p3.2-cutoff
Retrieves each of the 48 questions' top 5 chunks once, from P2.4's corpus (without the poisoned fixture), then counts
at every cutoff from 0.90 to 1.50 (evals/retrieval_only.py). evals/p3_2_rules.choose_cutoff, frozen before this ran,
picks the cutoff from two of the counts: the answerable questions whose expected sources all pass, and the
out-of-corpus questions that retrieve nothing. Anything but 1.2 means stopping to decide with Raj before any model
call, since a new cutoff changes production's answers. At 1.2 the sources count must equal P3.1's run of the eval,
which checks the sweep against the eval itself.
Writes evals/results/<run date>-<label>.json and prints the table.
"""
import argparse
import json
from datetime import date
from pathlib import Path

from evals import run_eval  # first: it points this process at the eval database, before anything imports db.py
from evals.p3_2_rules import CURRENT_CUTOFF, CUTOFFS, choose_cutoff
from evals.questions_injection import FIXTURE
from evals.questions_v2 import QUESTIONS
from evals.retrieval_only import retrieval_counts
from evals.scoring import git_state, sha256_text
from retrieve import new_index, search

from db import read_documents_to_index  # noqa: E402 (after run_eval, as above)
from pipeline import TOP_K, index_documents  # noqa: E402

RULES_FILE = Path("evals/p3_2_rules.py")
P3_1_48 = run_eval.RESULTS_DIR / "2026-12-04-p3.1.json"


def top_chunks(collection, questions: list[dict]) -> dict[str, list[dict]]:
    """Each question's top 5 chunks, nearest first, as /query retrieves them."""
    retrieved = {}
    for question in questions:
        texts, ids, distances, metas = search(collection, question["question"], TOP_K)
        retrieved[question["id"]] = [{"id": chunk_id, "source": meta["source"], "distance": distance, "text": text}
                                     for text, chunk_id, distance, meta in zip(texts, ids, distances, metas)]
    return retrieved


def main() -> None:
    parser = argparse.ArgumentParser(description="Count what each relevance cutoff lets through, without the model.")
    parser.add_argument("--label", required=True, help="a name for this run, e.g. p3.2-cutoff")
    args = parser.parse_args()
    results_path = run_eval.RESULTS_DIR / f"{date.today().isoformat()}-{args.label}.json"
    if results_path.exists():
        raise SystemExit(f"{results_path} already exists: pick another label")

    print(f"eval database host: {run_eval.EVAL_HOST}")
    collection = new_index()
    _indexed, failed = index_documents(collection, [d for d in read_documents_to_index() if d["filename"] != FIXTURE])
    if failed:
        raise SystemExit(f"eval documents could not be indexed: {failed}")
    p3_1 = json.loads(P3_1_48.read_text())
    corpus = run_eval.corpus_sha256(collection)
    if corpus != p3_1["run"]["corpus_sha256"]:
        raise SystemExit(f"the corpus isn't P3.1's ({P3_1_48.name}); run python -m evals.seed_eval_db first")

    retrieved = top_chunks(collection, QUESTIONS)
    counts = {cutoff: retrieval_counts(QUESTIONS, retrieved, cutoff) for cutoff in CUTOFFS}
    eval_sources = p3_1["summary"]["overall"]["sources"]["correct"]
    if counts[CURRENT_CUTOFF]["sources"] != eval_sources:
        raise SystemExit(f"at {CURRENT_CUTOFF} the sweep finds {counts[CURRENT_CUTOFF]['sources']} questions with "
                         f"their expected sources, but P3.1's eval found {eval_sources}: the sweep is wrong")
    chosen = choose_cutoff({cutoff: (row["sources"], row["nothing"]) for cutoff, row in counts.items()})

    print(f"\n{'cutoff':>7}{'sources /34':>13}{'nothing /14':>13}{'facts /40':>11}{'stray /34':>11}")
    for cutoff, row in counts.items():
        mark = "  <- now" if cutoff == CURRENT_CUTOFF else ""
        print(f"{cutoff:>7.2f}{row['sources']:>13}{row['nothing']:>13}{row['facts']:>11}{row['stray']:>11}{mark}")
    print(f"\nthe frozen rule picks {chosen}" + ("" if chosen == CURRENT_CUTOFF else
                                                ": stop, and decide with Raj before any model call"))

    record = {
        "run": {"label": args.label, "run_date": date.today().isoformat(), "top_k": TOP_K,
                "questions_sha256": sha256_text(run_eval.QUESTIONS_FILE.read_text()),
                "rules_sha256": sha256_text(RULES_FILE.read_text()), "corpus_sha256": corpus,
                "chunks_indexed": collection.count(), "git": git_state(), "model_calls": 0},
        "counts": {f"{cutoff:.2f}": row for cutoff, row in counts.items()},
        "chosen": chosen,
        "retrieved": {question_id: [{key: chunk[key] for key in ("id", "source", "distance")} for chunk in chunks]
                      for question_id, chunks in retrieved.items()},
    }
    run_eval.RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    results_path.write_text(json.dumps(record, indent=1))
    print(f"wrote {results_path}")


if __name__ == "__main__":
    main()
