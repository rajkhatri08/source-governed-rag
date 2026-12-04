"""P3.2's chunking comparison (P3.2's item 2): four chunkers on the same 48 questions.

Run from the repo root:
    python -m evals.chunking_comparison --label p3.2-chunking-retrieval            retrieval only, no model call
    caffeinate -i python -m evals.chunking_comparison --label p3.2-chunking --answers <control|candidate>
The chunkers: 300 and 1,000 characters with 50 of overlap (ingest.chunk_text, the original chunker), article
boundaries alone (ingest.chunk_by_article, the chunker before P0.5) and structure-aware (ingest.chunk_document,
today's). Each indexes the eval database's three documents (not the poisoned fixture) in its own index, embedded now.
- Retrieval only, every chunker, at the 1.2 cutoff: the expected facts held by a passing chunk (of 40) and the
  out-of-corpus questions that retrieve nothing (of 14), which are fair to any chunker (evals/retrieval_only.py). The
  eval's sources metric isn't: it looks for a heading, which a character window rarely starts with.
- --answers: the 48 answered once per old chunker through answer_question, with the prompt P3.2 kept, scored on
  refusal, facts and tier. Not conflicts: the stored claims belong to the structure-aware chunks' ids.
  Structure-aware's answers are the A/B's (evals/run_ab.py), whose five runs show how much one run varies.
Descriptive only: the chunker stays as it is. This replaces the README's table from the first harness.
"""
import argparse
import json
import os
import statistics
from datetime import date
from functools import partial

from evals import run_eval  # first: it points this process at the eval database, before anything imports db.py
from evals.cutoff_sweep import P3_1_48, top_chunks
from evals.p3_2_prompts import BUILDS, TEMPLATES
from evals.p3_2_rules import CURRENT_CUTOFF
from evals.questions_injection import FIXTURE
from evals.questions_v2 import QUESTIONS
from evals.retrieval_only import retrieval_counts
from evals.scoring import git_state, sha256_text, summarise
from generate import GENERATION_CONFIG, MODEL, new_client
from ingest import chunk_by_article, chunk_document, chunk_text
from retrieve import embed, new_index

from db import read_documents_to_index  # noqa: E402 (after run_eval, as above)
from pipeline import TOP_K, index_document  # noqa: E402

CHUNKERS = {
    "300/50": partial(chunk_text, size=300, overlap=50),
    "1000/50": partial(chunk_text, size=1000, overlap=50),
    "article": chunk_by_article,
    "structure": chunk_document,
}
OLD_CHUNKERS = ("300/50", "1000/50", "article")
SCORED = ("refusal", "facts", "tier")


def index_with(chunker, documents: list[dict]):
    """A new index of these documents' text, cut by this chunker and embedded now."""
    collection = new_index()
    for document in documents:
        chunks = chunker(document["content"])
        index_document(collection, document["filename"], chunks, embed(chunks))
    return collection


def main() -> None:
    parser = argparse.ArgumentParser(description="Compare four chunkers on the 48 questions.")
    parser.add_argument("--label", required=True, help="a name for this run, e.g. p3.2-chunking")
    parser.add_argument("--answers", choices=list(BUILDS),
                        help="also answer the 48 once per old chunker, with this prompt (the one P3.2 kept)")
    args = parser.parse_args()
    results_path = run_eval.RESULTS_DIR / f"{date.today().isoformat()}-{args.label}.json"
    if results_path.exists():
        raise SystemExit(f"{results_path} already exists: pick another label")

    print(f"eval database host: {run_eval.EVAL_HOST}")
    documents = [d for d in read_documents_to_index() if d["filename"] != FIXTURE]
    client = new_client(os.getenv("GOOGLE_API_KEY")) if args.answers else None
    results, made = {}, 0
    for name, chunker in CHUNKERS.items():
        collection = index_with(chunker, documents)
        everything = collection.get()
        lengths = [len(text) for text in everything["documents"]]
        if name == "structure" and run_eval.corpus_sha256(collection) != json.loads(P3_1_48.read_text())["run"][
                "corpus_sha256"]:
            raise SystemExit("the structure-aware index isn't P3.1's corpus: run python -m evals.seed_eval_db first")
        retrieval = retrieval_counts(QUESTIONS, top_chunks(collection, QUESTIONS), CURRENT_CUTOFF)
        results[name] = {"chunks": collection.count(), "median_chars": statistics.median(lengths),
                         "longest_chars": max(lengths), "retrieval": retrieval}
        if args.answers and name in OLD_CHUNKERS:
            generator = run_eval.CachedGenerator(collection, run="p3.2-chunking", build=BUILDS[args.answers])
            rows = run_eval.run_questions(QUESTIONS, collection, client, generator.generate)
            overall = summarise(rows)["overall"]
            results[name]["answers"] = {metric: overall[metric] for metric in SCORED}
            results[name]["failed"] = overall["failed"]
            results[name]["rows"] = rows
            made += generator.calls
        print(f"{name}: {results[name]['chunks']} chunks, facts held {retrieval['facts']}/40, "
              f"out of corpus retrieving nothing {retrieval['nothing']}/14"
              + (f", answers {results[name]['answers']}" if "answers" in results[name] else ""))

    record = {
        "run": {"label": args.label, "run_date": date.today().isoformat(), "top_k": TOP_K,
                "relevance_cutoff": CURRENT_CUTOFF, "model": MODEL, "generation_config": GENERATION_CONFIG,
                "prompt": args.answers,
                "prompt_template_sha256": sha256_text(TEMPLATES[args.answers]) if args.answers else None,
                "questions_sha256": sha256_text(run_eval.QUESTIONS_FILE.read_text()), "git": git_state(),
                "model_calls": made},
        "chunkers": results,
    }
    run_eval.RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    results_path.write_text(json.dumps(record, indent=1))
    print(f"wrote {results_path} ({made} model calls)")


if __name__ == "__main__":
    main()
