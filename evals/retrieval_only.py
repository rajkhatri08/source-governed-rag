"""Retrieval-only counts for P3.2's cutoff sweep and chunking comparison: what the relevance filter lets through for
each of the 48 questions, with no model call. Pure: the scripts retrieve (evals/cutoff_sweep.py,
evals/chunking_comparison.py), and this counts, with the eval's own scoring functions (evals/scoring.py).
"""
from evals.scoring import missing_facts, missing_sources


def passing(chunks: list[dict], cutoff: float) -> list[dict]:
    """The chunks the relevance filter keeps: strictly below the cutoff, as govern.py's filter does."""
    return [chunk for chunk in chunks if chunk["distance"] < cutoff]


def retrieval_counts(questions: list[dict], retrieved: dict[str, list[dict]], cutoff: float) -> dict:
    """For one cutoff, from each question's top chunks (each {"source", "distance", "text"}, by question id):
    - sources: answerable questions whose expected sources all pass, the eval's sources metric (of 34);
    - nothing: out-of-corpus questions with no chunk passing (of 14);
    - facts: expected facts held by a passing chunk, P0.5's retrieval-only check (of 40), fair to any chunker;
    - stray: answerable questions where a document their labels don't name passes, which can change a tier (of 34).
    """
    counts = {"sources": 0, "nothing": 0, "facts": 0, "stray": 0}
    for question in questions:
        chunks = passing(retrieved[question["id"]], cutoff)
        if not question["answerable"]:
            counts["nothing"] += not chunks
            continue
        counts["sources"] += not missing_sources(chunks, question["expected_sources"])
        held = " ".join(chunk["text"] for chunk in chunks)
        counts["facts"] += len(question["expected_facts"]) - len(missing_facts(held, question["expected_facts"]))
        named = {document for document, _heading in question["expected_sources"]}
        counts["stray"] += any(chunk["source"] not in named for chunk in chunks)
    return counts
