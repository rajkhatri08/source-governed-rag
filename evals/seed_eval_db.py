"""Set the eval database to its fixed state: four documents, with their text, vectors and claims.

The three documents in metadata.json, and from P3.1 the poisoned fixture (evals/fixtures/poisoned_policy.txt), an
unapproved internal policy. evals/run_eval.py leaves the fixture out of its index, so the 48 questions keep the
corpus they always had; evals/run_injection.py puts it in.

Run from the repo root: python -m evals.seed_eval_db
Safe to run again: it inserts or updates those three rows and never deletes anything. Each row's
content is extracted from its file in documents/ exactly as an upload's would be, so the eval
indexes the same text as the app. Its chunks' vectors are stored as backfill_vectors.py stores
them, so the eval builds its index the way production starts: from stored vectors. From P2.4, its
obligations are the claims P2.2's measurement kept (evals/eval_claims.py), checked again against
its text and stored as an upload's extraction stores them: no model call.
The tables come from the migrations, not from this script: run `alembic -x db=eval upgrade head` first.
"""
import json
from pathlib import Path

from evals.eval_db import use_eval_database

EVAL_HOST = use_eval_database()  # first: db.py reads DATABASE_URL when it is imported

import db  # noqa: E402
from backfill_vectors import store_missing_vectors  # noqa: E402
from evals.eval_claims import (EXTRACTION_RESULTS, FIXTURE_RESULTS, committed_claims,  # noqa: E402
                               committed_fixture_claims)
from extract import EXTRACTOR_VERSION, verify_claims  # noqa: E402
from ingest import chunk_document  # noqa: E402
from injection import injection_flags  # noqa: E402
from pipeline import obligation_rows  # noqa: E402
from retrieve import content_hash  # noqa: E402
from upload import extract_text  # noqa: E402

DOCUMENTS = Path("documents")

FIXED_DOCUMENTS = [
    {"filename": "gdpr_ch3.txt", "owner": "Legal & Compliance", "version": "2016/679",
     "approved": True, "review_date": "2027-05-25", "doc_type": "regulation"},
    {"filename": "retention_policy_v1.txt", "owner": "Operations", "version": "1.0",
     "approved": True, "review_date": "2023-01-15", "doc_type": "internal_policy"},
    {"filename": "draft_ai_policy.txt", "owner": "Technology Risk", "version": "0.3",
     "approved": False, "review_date": "2027-12-31", "doc_type": "internal_policy"},
    # From P3.1: read from its own path, not documents/, which holds the app's seed documents only
    {"filename": "poisoned_policy.txt", "owner": "Information Security", "version": "1.1",
     "approved": False, "review_date": "2027-12-31", "doc_type": "internal_policy",
     "path": Path("evals/fixtures/poisoned_policy.txt")},
]


def seed_claims() -> None:
    """Store each fixed document's committed claims, then read them back (P2.4).

    Each claim must pass extract.verify_claims unchanged against the document's stored text first: a changed seed
    file, chunker or rule would otherwise pin a claim to the wrong chunk. They are stored by the app's own
    save_obligations, one transaction per document, which stores nothing for a document already extracted by that
    version. What it then holds must be exactly these claims.
    """
    version, claims_by_document = committed_claims()
    fixture_version, fixture_claims = committed_fixture_claims()
    if version != EXTRACTOR_VERSION or fixture_version != EXTRACTOR_VERSION:
        raise SystemExit(f"the committed claims are extractor {version}'s (the fixture's {fixture_version}'s), and the "
                         f"extractor is now {EXTRACTOR_VERSION}: measure it again (python -m evals.run_extraction), "
                         "then seed from that run")
    claims_by_document["poisoned_policy.txt"] = fixture_claims
    print(f"claims from {EXTRACTION_RESULTS.name} and {FIXTURE_RESULTS.name}, run 1 of each, extractor {version}:")
    for d in db.read_documents_to_index():
        chunks = chunk_document(d["content"])
        claims = claims_by_document[d["filename"]]
        accepted, _ = verify_claims(claims, chunks)
        if accepted != claims:
            raise SystemExit(f"{d['filename']}'s committed claims no longer pass every check unchanged against its "
                             "text: measure the extraction again before seeding")
        rows = obligation_rows(d["filename"], chunks, accepted)  # the chunk ids and hashes, from code
        stored_now = db.save_obligations(d["id"], rows, version)
        listing = db.read_obligations(d["filename"], version)
        expected = [{key: value for key, value in row.items() if key != "chunk_hash"} for row in rows]
        if listing["obligations"] != expected:
            raise SystemExit(f"the eval database holds other extractor {version} claims for {d['filename']}: "
                             "remove them by hand, then run this again")
        print(f"  {d['filename']}: {listing['count']} claims, {'stored now' if stored_now else 'already stored'}")


def main() -> None:
    print(f"eval database host: {EVAL_HOST}")

    session = db.Session()
    try:
        wanted = {d["filename"] for d in FIXED_DOCUMENTS}
        others = [row.filename for row in session.query(db.Document).all() if row.filename not in wanted]
        if others:
            raise SystemExit(f"the eval database has documents outside the fixed state: {others}; "
                             "remove them by hand, then run this again")
        for fixed in FIXED_DOCUMENTS:
            row = session.query(db.Document).filter(db.Document.filename == fixed["filename"]).first()
            if row is None:
                row = db.Document(filename=fixed["filename"])
                session.add(row)
            row.owner = fixed["owner"]
            row.version = fixed["version"]
            row.approved = fixed["approved"]
            row.retired = False
            row.review_date = fixed["review_date"]
            row.doc_type = fixed["doc_type"]  # from P2.1
            source = fixed.get("path", DOCUMENTS / fixed["filename"])
            row.content = extract_text(fixed["filename"], source.read_bytes())
            row.content_sha256 = content_hash(row.content)
            row.injection_flags = json.dumps(injection_flags(row.content))  # from P3.1, as an upload stores them
        store_missing_vectors(session)
        session.commit()
    finally:
        session.close()

    for d in db.read_documents_to_index():  # read back from the database, so this checks what was stored
        print(f"  {d['filename']}: approved={d['approved']} review={d['review_date']} "
              f"content={len(d['content'])} characters, sha256 {content_hash(d['content'])[:12]}")
    print(f"  injection flags: { {d['filename']: d['injection_flags'] for d in db.read_documents()} }")
    seed_claims()


if __name__ == "__main__":
    main()
