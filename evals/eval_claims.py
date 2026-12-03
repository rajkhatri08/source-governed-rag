"""The eval database's obligations (P2.4): the claims P2.2's measurement kept from the seed documents in its run 1, as
committed. No database, and nothing happens on import.

Seeded from the committed file rather than a live model call, so the eval's conflict scores don't change with each
seeding. evals/seed_eval_db.py stores them; tests/test_comparison.py compares exactly the same claims.
"""
import json
from pathlib import Path

EXTRACTION_RESULTS = Path(__file__).resolve().parent / "results" / "2026-12-01-extraction-p2.2.json"


def committed_claims() -> tuple[str, dict[str, list[dict]]]:
    """The extractor version that made them, and each seed document's kept claims by filename, from run 1.

    Each claim is as extract.verify_claims kept it: chunk (its number), quote, topic, obligation, recipient, value,
    unit and hours.
    """
    results = json.loads(EXTRACTION_RESULTS.read_text())
    run = results["runs"][0]
    return results["extractor_version"], {document["filename"]: document["accepted"] for document in run["documents"]}
