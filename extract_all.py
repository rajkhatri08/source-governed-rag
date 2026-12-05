"""Extract the obligations of every active document the current extractor hasn't extracted (P2.2).

Run from the repo root:
    python extract_all.py --dry-run    list the documents it would extract; no model call, nothing changed
    python extract_all.py              extract them: one model call per document

DATABASE_URL comes from the shell if it is set there, else .env (Ship 3: DATABASE_URL='<Neon URL>' ...); the model's
key is GOOGLE_API_KEY, from .env. It picks up the documents never extracted (uploaded before P2.2), those whose
extraction failed, and those extracted by another extractor version. Each document is its own transaction
(pipeline.extract_and_store), not the whole run as in backfill_vectors.py: a model call takes seconds, and a busy model
is waited for up to about 4 minutes, so a failure halfway keeps the documents already done. Idempotent: a second run
finds nothing to do and calls nothing.

From Ship 3.1 it stops at the first document whose extraction the model provider refused access for (a bad key, its
billing, its location): every other one would be refused the same way. That document is marked failed, the rest are
left as they were, and it says why and exits 1. A run after the access is fixed picks them all up.
"""
import argparse
import logging
import os
from urllib.parse import urlparse

import db
from extract import EXTRACTOR_VERSION
from generate import new_client
from ingest import chunk_document
from pipeline import extract_and_store

# Seconds to wait after each "model unavailable" before trying again, as evals/run_eval.py waits. An upload doesn't
# wait: a visitor is waiting for it.
RETRY_WAITS = [15, 30, 60, 120]


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Extract the obligations of the documents not yet extracted.")
    parser.add_argument("--dry-run", action="store_true", help="list the documents; call nothing, change nothing")
    args = parser.parse_args(argv)
    # The extraction's own log lines: each rejected claim's reason, and each document's counts, seconds and tokens
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    parsed = urlparse(db.DATABASE_URL)
    print(f"database: {parsed.hostname}/{parsed.path.lstrip('/')}")
    documents = db.read_documents_to_extract(EXTRACTOR_VERSION)
    if args.dry_run:
        for document in documents:
            print(f"  would extract {document['filename']}")
        print(f"dry run: {len(documents)} documents to extract with extractor version {EXTRACTOR_VERSION}; "
              "nothing was called or changed")
        return

    client = new_client(os.getenv("GOOGLE_API_KEY"))  # db.py has loaded .env
    failed = 0
    for document in documents:
        result = extract_and_store(client, document["id"], document["filename"], chunk_document(document["content"]),
                                   retry_waits=RETRY_WAITS)
        failed += result["status"] == "failed"
        print(f"  {result['status']:6} {document['filename']}: {result['accepted']} obligations kept, "
              f"{result['rejected']} rejected")
        if result.get("access_denied"):
            raise SystemExit(f"stopped: model access denied ({result['access_denied']}). Every other document would "
                             "be refused the same way, so they were left as they were. Fix the access (for used-up "
                             "prepayment credits, AI Studio's billing), then run this again")
    print(f"{len(documents) - failed} of {len(documents)} documents extracted with extractor version "
          f"{EXTRACTOR_VERSION}")
    if failed:
        raise SystemExit(1)  # so a shell sees that some failed; running it again tries them again


if __name__ == "__main__":
    main()
