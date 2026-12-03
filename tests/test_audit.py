import json
from datetime import datetime, timedelta, timezone

from db import AuditEntry, audit_entry_to_dict, new_audit_entry

IST = timezone(timedelta(hours=5, minutes=30))
CHUNKS = [
    {"chunk_id": "gdpr_ch3.txt::15::aaaaaaaaaaaa", "source": "gdpr_ch3.txt",
     "content_hash": "a" * 64, "distance": 0.785},
    {"chunk_id": "retention_policy_v1.txt::1::bbbbbbbbbbbb", "source": "retention_policy_v1.txt",
     "content_hash": "b" * 64, "distance": 0.930},
]


# One report as govern.compare_obligations writes it (P2.3), cut down to what the audit row must carry intact
CONFLICT = {"topic": "breach_notification", "status": "GAP",
            "reason": "retention_policy_v1.txt (30 days) is laxer than the floor of 72 hours set by gdpr_ch3.txt.",
            "floor": {"source": "gdpr_ch3.txt", "value": 72, "unit": "hours", "hours": 72, "recipient": None,
                      "quote": "not later than 72 hours"},
            "regulations": [], "policies": [{"source": "retention_policy_v1.txt", "verdict": "gap"}]}


def entry(chunks: list[dict], conflicts: list[dict] | None = None) -> AuditEntry:
    return new_audit_entry("How fast must a breach be reported?", answer="Within 72 hours.", tier="SILVER",
                           reason="source past review date: retention_policy_v1.txt", chunks=chunks, warnings=[],
                           conflicts=conflicts or [])


def test_no_passing_chunk_records_no_distance_rather_than_zero():
    row = entry([])
    assert row.top_distance is None
    assert json.loads(row.sources) == []
    assert json.loads(row.chunks) == []


def test_the_row_records_the_answer_each_chunk_used_and_the_best_distance():
    row = entry(CHUNKS)
    assert row.answer == "Within 72 hours."
    assert row.top_distance == 0.785
    assert json.loads(row.sources) == ["gdpr_ch3.txt::15::aaaaaaaaaaaa", "retention_policy_v1.txt::1::bbbbbbbbbbbb"]
    assert json.loads(row.chunks) == CHUNKS


def test_a_new_row_is_stamped_in_utc():
    assert entry([]).created_at.utcoffset() == timedelta(0)


def test_created_at_is_reported_in_utc_whatever_zone_postgres_returns_it_in():
    row = entry(CHUNKS)
    row.created_at = datetime(2026, 11, 20, 17, 15, tzinfo=IST)  # how local Postgres (Asia/Kolkata) hands it back
    assert audit_entry_to_dict(row)["timestamp"] == "2026-11-20T11:45:00+00:00"


def test_a_row_from_before_p0_2_reads_with_null_answer_and_chunks():
    old = AuditEntry(id=1, timestamp=datetime(2026, 8, 30, 21, 5), question="Who is the DPO?", tier="BRONZE",
                     reason="no relevant source in the corpus", top_distance=0.0, sources="[]", warnings="[]")
    read = audit_entry_to_dict(old)
    assert read["answer"] is None
    assert read["chunks"] is None
    assert read["timestamp"] == "2026-08-30T21:05:00"  # no offset: the zone it was written in is unknown
    assert read["top_distance"] == 0.0  # old rows keep what they recorded


def test_the_row_records_the_conflicts_found_and_an_empty_list_when_there_were_none():
    assert audit_entry_to_dict(entry(CHUNKS, [CONFLICT]))["conflicts"] == [CONFLICT]
    assert json.loads(entry(CHUNKS).conflicts) == []  # compared, and no topic had two comparable sources


def test_a_row_from_before_p2_4_reads_with_null_conflicts_not_an_empty_list():
    old = entry(CHUNKS)
    old.conflicts = None  # written before migration 0008: nothing was compared, which [] would deny
    assert audit_entry_to_dict(old)["conflicts"] is None
