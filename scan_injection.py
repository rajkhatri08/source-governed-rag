"""Fill documents.injection_flags: the upload scanner (injection.py) run over each document's stored text.

Run from the repo root:
    python scan_injection.py --dry-run     report what it would store; change nothing
    python scan_injection.py               scan every row never scanned (injection_flags null)
    python scan_injection.py --all         scan every row again: needed after a change to injection.PATTERNS

From P3.1 an upload is scanned when it arrives; this scans the rows stored before, retired ones included, since a
reinstated document comes back with the flags it has. DATABASE_URL comes from the shell if it is set there, else .env.
Idempotent: without --all a scanned row is left alone, so a second run changes nothing. Everything happens in one
transaction: if anything goes wrong, nothing is changed. A row without stored text can't be scanned and stays null.
"""
import argparse
import json
from urllib.parse import urlparse

import db
from injection import injection_flags, patterns_sha256


def main(argv: list[str] | None = None) -> None:
    """`argv` are the command-line arguments (the shell's when None): tests pass their own."""
    parser = argparse.ArgumentParser(description="Scan stored documents for instruction-like text.")
    parser.add_argument("--dry-run", action="store_true", help="report what would change, then roll back")
    parser.add_argument("--all", action="store_true", help="scan every row again, not only those never scanned")
    args = parser.parse_args(argv)

    parsed = urlparse(db.DATABASE_URL)
    print(f"database: {parsed.hostname}/{parsed.path.lstrip('/')}")
    print(f"patterns sha256: {patterns_sha256()}")

    session = db.Session()
    try:
        query = session.query(db.Document)
        if not args.all:
            query = query.filter(db.Document.injection_flags.is_(None))
        rows = query.order_by(db.Document.id).all()
        print(f"rows to scan: {len(rows)}")
        for row in rows:
            if row.content is None:
                print(f"  can't scan {row.filename}: no stored text (backfill_content.py fills it)")
                continue
            flags = injection_flags(row.content)
            row.injection_flags = json.dumps(flags)
            print(f"  {'FLAGGED ' if flags else 'clean   '} {row.filename}{': ' + ', '.join(flags) if flags else ''}")
        if args.dry_run:
            session.rollback()
            print("dry run: nothing was changed")
        else:
            session.commit()
            print("committed")
    finally:
        session.close()


if __name__ == "__main__":
    main()
