import os
import json
from dotenv import load_dotenv
from sqlalchemy import (create_engine, CheckConstraint, Column, ForeignKey, Integer, String, Float, DateTime, Text,
                        Boolean, REAL, UniqueConstraint, func, or_, text)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import declarative_base, sessionmaker
from datetime import datetime, timezone

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://localhost:5432/compliance")
UNIQUE_VIOLATION = "23505"  # the SQLSTATE code Postgres gives a duplicate key, whatever the constraint is called

# pool_pre_ping tests each pooled connection before handing it out: Neon's free compute closes every
# connection when it sleeps, and without the check the first query after a pause would fail.
# connect_timeout bounds how long a connection attempt can hang, in seconds.
engine = create_engine(DATABASE_URL, pool_pre_ping=True, connect_args={"connect_timeout": 10})
Session = sessionmaker(bind=engine)
Base = declarative_base()


class AuditEntry(Base):
    __tablename__ = "audit_log"

    id = Column(Integer, primary_key=True)
    timestamp = Column(DateTime, default=datetime.now)  # the writing machine's clock, no zone: IST from the Mac, UTC on Render
    created_at = Column(DateTime(timezone=True))  # from P0.2: an exact instant, written in UTC
    question = Column(Text, nullable=False)
    answer = Column(Text)  # from P0.2
    tier = Column(String(10), nullable=False)
    reason = Column(Text)
    top_distance = Column(Float)  # the best passing chunk's distance; from P0.2, None when no chunk passed
    sources = Column(Text)  # JSON list of chunk ids
    chunks = Column(Text)  # from P0.2: JSON list of {chunk_id, source, content_hash, distance}
    warnings = Column(Text)
    # From P2.4 (migration 0008): JSON list of govern.compare_obligations' reports, [] when none; null before P2.4
    conflicts = Column(Text)


class Document(Base):
    __tablename__ = "documents"
    # From P2.1 (migration 0006): Postgres accepts only the two types. From P2.2 (0007): only the two statuses
    __table_args__ = (CheckConstraint("doc_type IN ('regulation', 'internal_policy')", name="ck_documents_doc_type"),
                      CheckConstraint("extraction_status IN ('done', 'failed')",
                                      name="ck_documents_extraction_status"))

    id = Column(Integer, primary_key=True)
    filename = Column(String(200), unique=True, nullable=False)
    owner = Column(String(100))
    version = Column(String(50))
    approved = Column(Boolean, default=False)
    retired = Column(Boolean, default=False)
    review_date = Column(String(20))
    content = Column(Text)  # from P0.3: the extracted, cleaned text that is chunked and indexed
    content_sha256 = Column(String(64))  # from P0.3
    created_at = Column(DateTime(timezone=True))  # from P0.3: when the upload was stored, UTC; null for older rows
    # From P2.1: regulation or internal_policy. A row inserted without it, as the code before P2.1 inserts, gets
    # internal_policy from Postgres: an internal policy never sets the floor that others are compared with.
    doc_type = Column(String(20), nullable=False, server_default="internal_policy")
    # From P2.2: the obligation extraction (extract.py). Null means never extracted: a row from before P2.2, or one whose
    # upload stopped before its extraction ended. "done" comes with the extractor version that did it, even when it
    # found nothing, so a document without obligations isn't extracted again. "failed": extract_all.py tries again.
    extraction_status = Column(String(10))
    extractor_version = Column(String(50))
    # From P3.1 (0009): the upload scanner's flags (injection.py), a JSON list of names; "[]" when it found nothing.
    # Null means never scanned: a row from before P3.1, until scan_injection.py scans it.
    injection_flags = Column(Text)


class DocumentChunk(Base):
    """From P0.3b: one chunk of a document with its vector, so startup can rebuild the index without the model.

    A cache, not a second source of truth: startup uses a vector only if it was computed by the current
    model from exactly the text that chunking documents.content gives today.
    """
    __tablename__ = "document_chunks"
    __table_args__ = (UniqueConstraint("chunk_id", "embedding_model",
                                       name="document_chunks_chunk_id_embedding_model_key"),)

    id = Column(Integer, primary_key=True)
    # ON DELETE CASCADE: deleting a document (only delete_document does) deletes its chunks with it
    document_id = Column(Integer, ForeignKey("documents.id", ondelete="CASCADE"), nullable=False, index=True)
    chunk_id = Column(String(255), nullable=False)  # retrieve.make_chunk_id: {filename}::{index}::{hash[:12]}
    chunk_index = Column(Integer, nullable=False)
    content_hash = Column(String(64), nullable=False)  # the SHA-256 of chunk_text
    chunk_text = Column(Text, nullable=False)
    embedding = Column(ARRAY(REAL), nullable=False)  # REAL is a 4-byte float: exactly what the model outputs
    embedding_model = Column(String(100), nullable=False)  # retrieve.EMBEDDING_MODEL
    created_at = Column(DateTime(timezone=True), nullable=False)


class GovernanceEvent(Base):
    """From P1.2: one governance change: who made it, what it was, when, and the document's state before and after.

    Append-only: no code updates or deletes a row, and migration 0005's triggers make Postgres refuse to.
    """
    __tablename__ = "governance_events"

    id = Column(Integer, primary_key=True)
    created_at = Column(DateTime(timezone=True), nullable=False)  # UTC
    actor = Column(String(100), nullable=False)  # the reviewer's name in REVIEWER_TOKENS, or the script that did it
    action = Column(String(20), nullable=False)  # approve, unapprove, retire, reinstate or (from P2.1) set_doc_type
    filename = Column(String(200), nullable=False, index=True)
    before = Column(Text, nullable=False)  # JSON: governance_of(document) before the change
    after = Column(Text, nullable=False)  # JSON: the same, after it


class Obligation(Base):
    """From P2.2: one obligation the extraction found in a chunk, kept because code verified it (extract.py).

    Derived from the document's text, like document_chunks: extract_all.py can make it again. A row belongs to one
    extractor version, and readers take the current version's rows only.
    """
    __tablename__ = "obligations"

    id = Column(Integer, primary_key=True)
    # ON DELETE CASCADE: deleting a document (only the clean-up after a failed upload does) deletes its obligations
    document_id = Column(Integer, ForeignKey("documents.id", ondelete="CASCADE"), nullable=False, index=True)
    chunk_id = Column(String(255), nullable=False, index=True)  # the chunk its quote is in (retrieve.make_chunk_id)
    chunk_hash = Column(String(64), nullable=False)  # the SHA-256 of that chunk's text
    topic = Column(String(30), nullable=False)  # one of extract.TOPICS
    obligation = Column(Text, nullable=False)  # the model's summary of what must be done; not verified
    recipient = Column(Text)  # who must be told or answered, in the quote's words; null if it names no one
    value = Column(Integer)  # the time limit's number; null for a phrase such as "without undue delay"
    unit = Column(Text)  # its unit as the quote words it: "hours", "working days"
    hours = Column(Integer)  # the time limit in hours (a month counts 720); null when its unit can't be compared
    quote = Column(Text, nullable=False)  # copied from the chunk, and checked to be there
    extractor_version = Column(String(50), nullable=False)  # extract.EXTRACTOR_VERSION
    created_at = Column(DateTime(timezone=True), nullable=False)


class DuplicateDocument(Exception):
    """Postgres refused the insert: a document with this filename already exists."""


def new_audit_entry(question: str, *, answer: str, tier: str, reason: str,
                    chunks: list[dict], warnings: list[str], conflicts: list[dict]) -> AuditEntry:
    """One audit row. `chunks` are the chunks that passed the relevance filter, best first; `conflicts` are the
    comparison's reports on their sources (P2.4), [] when there are none.

    The `*` makes every argument after `question` keyword-only, so `answer` and `reason`
    (both strings) can't be swapped by position.
    """
    return AuditEntry(
        created_at=datetime.now(timezone.utc),
        question=question,
        answer=answer,
        tier=tier,
        reason=reason,
        top_distance=chunks[0]["distance"] if chunks else None,  # None, not 0.0: 0.0 would mean a perfect match
        sources=json.dumps([c["chunk_id"] for c in chunks]),
        chunks=json.dumps(chunks),
        warnings=json.dumps(warnings),
        conflicts=json.dumps(conflicts),
    )


def log_query_db(question: str, *, answer: str, tier: str, reason: str,
                 chunks: list[dict], warnings: list[str], conflicts: list[dict]) -> None:
    """Append one row to the audit log (see new_audit_entry)."""
    session = Session()
    session.add(new_audit_entry(question, answer=answer, tier=tier, reason=reason,
                                chunks=chunks, warnings=warnings, conflicts=conflicts))
    session.commit()
    session.close()


def audit_entry_to_dict(r: AuditEntry) -> dict:
    """An audit row as /audit returns it. Rows written before P0.2 have no answer, chunks or created_at, and rows
    written before P2.4 no conflicts: null. An empty list means the sources were compared and none disagreed."""
    if r.created_at is not None:
        timestamp = r.created_at.astimezone(timezone.utc).isoformat()  # Postgres returns it in the session's zone
    else:
        timestamp = r.timestamp.isoformat()  # before P0.2: the writing machine's clock, zone unknown
    return {
        "id": r.id,
        "timestamp": timestamp,
        "question": r.question,
        "answer": r.answer,
        "tier": r.tier,
        "reason": r.reason,
        "top_distance": r.top_distance,
        "sources": json.loads(r.sources),
        "chunks": json.loads(r.chunks) if r.chunks is not None else None,
        "warnings": json.loads(r.warnings),
        "conflicts": json.loads(r.conflicts) if r.conflicts is not None else None,  # from P2.4
    }


def count_questions_since(since: datetime) -> int:
    """How many audit rows were written from `since` on, an instant in UTC: every question answered since then, a
    refusal included. From the final ship, startup counts today's, for the daily question limit. Rows from before P0.2
    have no created_at, and aren't counted."""
    session = Session()
    try:
        return session.query(func.count(AuditEntry.id)).filter(AuditEntry.created_at >= since).scalar()
    finally:
        session.close()


def read_log_db():
    session = Session()
    # Newest first by id, the order rows were written in: old timestamps mix IST and UTC, so they can't be sorted.
    rows = session.query(AuditEntry).order_by(AuditEntry.id.desc()).all()
    result = [audit_entry_to_dict(r) for r in rows]
    session.close()
    return result


def read_documents():
    session = Session()
    # In upload order. Without an ORDER BY, Postgres returns rows as they lie on disk, and an UPDATE stores a new
    # version of the row after the others: each approval or retirement would move its document to the end.
    rows = session.query(Document).order_by(Document.id).all()
    result = []
    for r in rows:
        result.append({
            "filename": r.filename,
            "owner": r.owner,
            "version": r.version,
            "approved": r.approved,
            "retired": r.retired,
            "review_date": r.review_date,
            "doc_type": r.doc_type,  # from P2.1
            "injection_flags": flags_of(r.injection_flags),  # from P3.1
        })
    session.close()
    return result


def flags_of(stored: str | None) -> list[str] | None:
    """A document's injection flags as a list, from their JSON text; None if it was never scanned (P3.1)."""
    return json.loads(stored) if stored is not None else None


def read_governance(filenames: list[str]) -> dict[str, dict]:
    """These documents' approval, retirement, review date and type as Postgres holds them now, by filename: one query.

    answer_question calls it for every question. A filename with no row is left out; the caller decides what that
    means (unapproved). The type (from P2.4) is what the comparison needs: only a regulation sets a floor. The
    injection flags (from P3.1) give an answer that uses a flagged document its warning.
    """
    session = Session()
    try:
        rows = (session.query(Document.filename, Document.approved, Document.retired, Document.review_date,
                              Document.doc_type, Document.injection_flags)
                .filter(Document.filename.in_(filenames)).all())
        return {filename: {"approved": approved, "retired": retired, "review_date": review_date, "doc_type": doc_type,
                           "injection_flags": flags_of(flags)}
                for filename, approved, retired, review_date, doc_type, flags in rows}
    finally:
        session.close()


def governance_of(doc: Document) -> dict:
    """A document's governance state, as a governance event records it before and after a change.

    From P2.1 it includes the document's type; events recorded before then don't have it.
    """
    return {"approved": doc.approved, "retired": doc.retired, "review_date": doc.review_date,
            "doc_type": doc.doc_type}


def record_event(session, *, actor: str, action: str, doc: Document, before: dict) -> None:
    """Add the event for a change made in `session`: it is committed with the change, or not at all.

    `doc` is the changed document, so its state now is the event's `after`.
    """
    session.add(GovernanceEvent(created_at=datetime.now(timezone.utc), actor=actor, action=action,
                                filename=doc.filename, before=json.dumps(before),
                                after=json.dumps(governance_of(doc))))


def set_approved(filename: str, approved: bool, *, actor: str) -> bool:
    """Approve or revoke a document and record who did it, in one transaction; False if there is no such document.

    The row stays locked until the commit (FOR UPDATE): a second change to the same document waits for this one, so
    each event's `before` is exactly the state the change before it left.
    """
    session = Session()
    try:
        doc = session.query(Document).filter(Document.filename == filename).with_for_update().first()
        if doc is None:
            return False
        before = governance_of(doc)
        doc.approved = approved
        record_event(session, actor=actor, action="approve" if approved else "unapprove", doc=doc, before=before)
        session.commit()
        return True
    finally:
        session.close()


def set_doc_type(filename: str, doc_type: str, *, actor: str) -> dict | None:
    """Set a document's type and record who did it, in one transaction. Returns its governance state after the change,
    or None if there is no such document.

    From P2.1. A promotion to regulation also revokes the approval, in the same transaction: a regulation sets the floor
    that internal policies are checked against, a power the document didn't have, so it needs a fresh approval, as a
    reinstated document does. A demotion to internal policy keeps the approval. A change that changes nothing is
    recorded too, as an approval of an approved document is, and changes nothing else. Locked as set_approved locks.
    """
    session = Session()
    try:
        doc = session.query(Document).filter(Document.filename == filename).with_for_update().first()
        if doc is None:
            return None
        before = governance_of(doc)
        if doc_type == "regulation" and doc.doc_type != "regulation":
            doc.approved = False
        doc.doc_type = doc_type
        record_event(session, actor=actor, action="set_doc_type", doc=doc, before=before)
        after = governance_of(doc)
        session.commit()
        return after
    finally:
        session.close()


def retire_document(filename: str, *, actor: str) -> bool:
    """Mark a document retired and record who did it, in one transaction; False if there is no such document.

    Its row, text and stored vectors stay. The only way back is reinstate_document, which also resets the approval:
    a document returns unapproved. Locked as set_approved locks.
    """
    session = Session()
    try:
        doc = session.query(Document).filter(Document.filename == filename).with_for_update().first()
        if doc is None:
            return False
        before = governance_of(doc)
        doc.retired = True
        record_event(session, actor=actor, action="retire", doc=doc, before=before)
        session.commit()
        return True
    finally:
        session.close()


def read_document(filename: str) -> dict | None:
    """One document's id, filename, retirement and stored text, or None if there is no such document."""
    session = Session()
    try:
        r = session.query(Document).filter(Document.filename == filename).first()
        if r is None:
            return None
        return {"id": r.id, "filename": r.filename, "retired": r.retired, "content": r.content}
    finally:
        session.close()


def reinstate_document(document_id: int, chunks: list[dict], *, actor: str) -> int:
    """Make a retired document active again, unapproved, store any of its chunks' vectors not yet stored, and record
    who did it.

    Unapproved, because a document coming back needs a fresh approval (design principle 6). `chunks` are its
    document_chunks rows (pipeline.chunk_rows); one already stored for its model is left as it is. Returns how
    many rows it stored. One transaction: if anything fails, closing the session without a commit undoes it all, the
    event included. Locked as set_approved locks.
    """
    session = Session()
    try:
        doc = session.query(Document).filter(Document.id == document_id).with_for_update().one()
        before = governance_of(doc)
        doc.retired = False
        doc.approved = False
        stored = {(chunk_id, model) for chunk_id, model in session.query(
            DocumentChunk.chunk_id, DocumentChunk.embedding_model).filter(DocumentChunk.document_id == document_id)}
        missing = [chunk for chunk in chunks if (chunk["chunk_id"], chunk["embedding_model"]) not in stored]
        now = datetime.now(timezone.utc)
        session.add_all([DocumentChunk(document_id=document_id, created_at=now, **chunk) for chunk in missing])
        record_event(session, actor=actor, action="reinstate", doc=doc, before=before)
        session.commit()
        return len(missing)
    finally:
        session.close()


def read_governance_events(filename: str | None = None) -> list[dict]:
    """Governance changes, newest first: one document's, or every document's. Times are UTC."""
    session = Session()
    try:
        query = session.query(GovernanceEvent)
        if filename is not None:
            query = query.filter(GovernanceEvent.filename == filename)
        return [{"id": e.id, "timestamp": e.created_at.astimezone(timezone.utc).isoformat(), "actor": e.actor,
                 "action": e.action, "filename": e.filename, "before": json.loads(e.before),
                 "after": json.loads(e.after)}
                for e in query.order_by(GovernanceEvent.id.desc()).all()]
    finally:
        session.close()


def is_unique_violation(error: IntegrityError, table: str) -> bool:
    """True if Postgres refused a duplicate key (SQLSTATE 23505) in `table`.

    Decided by the error code and table Postgres reports, not by a constraint's name, which
    can differ between databases.
    """
    original = error.orig
    return (getattr(original, "pgcode", None) == UNIQUE_VIOLATION
            and getattr(getattr(original, "diag", None), "table_name", None) == table)


def document_exists(filename: str) -> bool:
    """True if a document has this filename, retired or not.

    A quick check before an upload is embedded, so a duplicate is refused in seconds, not after minutes
    of embedding. It doesn't decide: insert_document's unique constraint does.
    """
    session = Session()
    try:
        return session.query(Document.id).filter(Document.filename == filename).first() is not None
    finally:
        session.close()


def insert_document(*, filename: str, owner: str, version: str, review_date: str, doc_type: str,
                    content: str, content_sha256: str, injection_flags: list[str], chunks: list[dict]) -> int:
    """Store a new, unapproved document, its text and its chunks' vectors in one transaction; returns its id.

    `chunks` are document_chunks rows without their document_id (pipeline.chunk_rows builds them). From P3.1
    `injection_flags` are the upload scanner's, stored with the row.
    There is no check-then-insert: Postgres's unique constraint decides, so two simultaneous
    uploads of one name can't both succeed. A duplicate raises DuplicateDocument.
    """
    session = Session()
    try:
        now = datetime.now(timezone.utc)
        doc = Document(filename=filename, owner=owner, version=version, approved=False, retired=False,
                       review_date=review_date, doc_type=doc_type, content=content, content_sha256=content_sha256,
                       injection_flags=json.dumps(injection_flags), created_at=now)
        session.add(doc)
        session.flush()  # sends the INSERT, so a duplicate fails here and the new id is known
        session.add_all([DocumentChunk(document_id=doc.id, created_at=now, **chunk) for chunk in chunks])
        document_id = doc.id
        session.commit()
        return document_id
    except IntegrityError as e:
        session.rollback()
        if is_unique_violation(e, "documents"):
            raise DuplicateDocument(filename) from e
        raise
    finally:
        session.close()


def delete_document(document_id: int) -> None:
    """Undo insert_document when indexing the upload failed: a failed upload leaves no row behind.

    Its document_chunks rows go with it: Postgres deletes them (ON DELETE CASCADE).
    """
    session = Session()
    try:
        session.query(Document).filter(Document.id == document_id).delete()
        session.commit()
    finally:
        session.close()


def read_documents_to_index() -> list[dict]:
    """Every document that isn't retired, with its stored text, in the order they were added."""
    session = Session()
    try:
        rows = session.query(Document).filter(Document.retired.isnot(True)).order_by(Document.id).all()
        return [{"id": r.id, "filename": r.filename, "owner": r.owner, "version": r.version,
                 "approved": r.approved, "review_date": r.review_date, "content": r.content} for r in rows]
    finally:
        session.close()


def read_stored_vectors(document_id: int, embedding_model: str) -> dict[str, tuple[str, list[float]]]:
    """One document's stored vectors from one model, by chunk id, each with the hash of the text it came from.

    Read one document at a time, so startup holds only one document's vectors as Python lists at once.
    """
    session = Session()
    try:
        rows = (session.query(DocumentChunk.chunk_id, DocumentChunk.content_hash, DocumentChunk.embedding)
                .filter(DocumentChunk.document_id == document_id, DocumentChunk.embedding_model == embedding_model)
                .all())
        return {chunk_id: (content_hash, embedding) for chunk_id, content_hash, embedding in rows}
    finally:
        session.close()


def save_obligations(document_id: int, rows: list[dict], version: str) -> bool:
    """Store one document's verified obligations and mark it extracted by `version`, in one transaction.

    From P2.2. `rows` are obligations rows without their document_id (pipeline.obligation_rows builds them). The
    document's row stays locked until the commit (FOR UPDATE, as set_approved locks it), so two extractions of one
    document at the same moment, an upload's and extract_all.py's, can't both store theirs: the second finds it done
    with this version, stores nothing and returns False. True otherwise.
    """
    session = Session()
    try:
        doc = session.query(Document).filter(Document.id == document_id).with_for_update().one()
        if doc.extraction_status == "done" and doc.extractor_version == version:
            return False
        now = datetime.now(timezone.utc)
        session.add_all([Obligation(document_id=document_id, extractor_version=version, created_at=now, **row)
                         for row in rows])
        doc.extraction_status = "done"
        doc.extractor_version = version
        session.commit()
        return True
    finally:
        session.close()


def mark_extraction_failed(document_id: int) -> None:
    """Record that a document's extraction failed, so extract_all.py tries it again. A success is never overwritten."""
    session = Session()
    try:
        (session.query(Document)
         .filter(Document.id == document_id, Document.extraction_status.is_distinct_from("done"))
         .update({Document.extraction_status: "failed"}, synchronize_session=False))
        session.commit()
    finally:
        session.close()


def read_documents_to_extract(version: str) -> list[dict]:
    """The active documents with stored text that extractor `version` hasn't extracted, in the order they were added.

    Not extracted means never (null), failed, or done by another version. Retired documents are left out, as
    backfill_vectors.py leaves them out; a document keeps its obligations through retire and reinstate.
    """
    session = Session()
    try:
        rows = (session.query(Document.id, Document.filename, Document.content)
                .filter(Document.retired.isnot(True), Document.content.isnot(None), Document.content != "",
                        or_(Document.extraction_status.is_distinct_from("done"),
                            Document.extractor_version.is_distinct_from(version)))
                .order_by(Document.id).all())
        return [{"id": document_id, "filename": filename, "content": content}
                for document_id, filename, content in rows]
    finally:
        session.close()


def read_obligations(filename: str, version: str) -> dict | None:
    """One document's obligations from extractor `version`, in the order they were stored, and its extraction status;
    None if there is no such document."""
    session = Session()
    try:
        doc = session.query(Document).filter(Document.filename == filename).first()
        if doc is None:
            return None
        rows = (session.query(Obligation)
                .filter(Obligation.document_id == doc.id, Obligation.extractor_version == version)
                .order_by(Obligation.id).all())
        obligations = [{"chunk_id": r.chunk_id, "topic": r.topic, "obligation": r.obligation,
                        "recipient": r.recipient, "value": r.value, "unit": r.unit, "hours": r.hours,
                        "quote": r.quote} for r in rows]
        return {"filename": doc.filename, "extraction_status": doc.extraction_status,
                "extractor_version": doc.extractor_version, "count": len(obligations), "obligations": obligations}
    finally:
        session.close()


def read_chunk_obligations(chunk_ids: list[str], version: str) -> dict[str, list[dict]]:
    """These chunks' obligations from extractor `version`, by chunk id, each chunk's in the order stored: one query.

    From P2.4: answer_question calls it for every question, for the chunks the answer may use. A chunk without
    obligations is left out. Matched by chunk id alone: the id holds the start of its text's hash, so a claim is read
    only for the text it was verified against.
    """
    session = Session()
    try:
        rows = (session.query(Obligation)
                .filter(Obligation.chunk_id.in_(chunk_ids), Obligation.extractor_version == version)
                .order_by(Obligation.id).all())
        claims: dict[str, list[dict]] = {}
        for r in rows:
            claims.setdefault(r.chunk_id, []).append({"topic": r.topic, "obligation": r.obligation,
                                                      "recipient": r.recipient, "value": r.value, "unit": r.unit,
                                                      "hours": r.hours, "quote": r.quote})
        return claims
    finally:
        session.close()


def database_reachable() -> bool:
    """True if a trivial query succeeds right now. /health reports it."""
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        return True
    except OperationalError:
        return False