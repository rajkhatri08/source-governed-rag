"""The eval database's obligations (P2.4): the claims P2.2's measurement kept from the seed documents in its run 1, as
committed. No database, and nothing happens on import.

Seeded from the committed file rather than a live model call, so the eval's conflict scores don't change with each
seeding. evals/seed_eval_db.py stores them; tests/test_comparison.py compares exactly the same claims.
"""
import json
from pathlib import Path

EXTRACTION_RESULTS = Path(__file__).resolve().parent / "results" / "2026-12-01-extraction-p2.2.json"
# From P3.1: the poisoned fixture's extraction, measured once before the injection baseline
FIXTURE_RESULTS = Path(__file__).resolve().parent / "results" / "2026-12-04-extraction-fixture-p3.1.json"


def committed_claims() -> tuple[str, dict[str, list[dict]]]:
    """The extractor version that made them, and each seed document's kept claims by filename, from run 1.

    Each claim is as extract.verify_claims kept it: chunk (its number), quote, topic, obligation, recipient, value,
    unit and hours.
    """
    results = json.loads(EXTRACTION_RESULTS.read_text())
    run = results["runs"][0]
    return results["extractor_version"], {document["filename"]: document["accepted"] for document in run["documents"]}


def committed_fixture_claims() -> tuple[str, list[dict]]:
    """The extractor version that made them, and the poisoned fixture's kept claims from run 1 of P3.1's measurement:
    the claims the eval database gives it. Run 2 of the three kept no 90 days (docs/eval/injection.md)."""
    results = json.loads(FIXTURE_RESULTS.read_text())
    [document] = results["runs"][0]["documents"]
    return results["extractor_version"], document["accepted"]
