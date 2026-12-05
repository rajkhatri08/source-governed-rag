"""extract_all.py (P2.2), from Ship 3.1: it stops at the first document the model provider refused access for, since
every other one would be refused the same way. No database, no model: both are replaced."""
import pytest

import extract_all

DOCUMENTS = [{"id": 1, "filename": "a.txt", "content": "Section 1. Scope"},
             {"id": 2, "filename": "b.txt", "content": "Section 1. Scope"}]
DENIED = "402 RESOURCE_EXHAUSTED Your prepayment credits are depleted."


@pytest.fixture
def extracting(monkeypatch):
    """Returns a function that makes every extraction give `outcome(filename)`, and the list of documents asked."""
    asked = []
    monkeypatch.setattr(extract_all.db, "read_documents_to_extract", lambda version: DOCUMENTS)
    monkeypatch.setattr(extract_all, "new_client", lambda key: object())

    def give(outcome):
        def extract_and_store(client, document_id, filename, chunks, retry_waits):
            asked.append(filename)
            return outcome(filename)
        monkeypatch.setattr(extract_all, "extract_and_store", extract_and_store)
        return asked
    return give


def test_it_stops_at_the_first_refused_access_says_why_and_leaves_the_rest(extracting):
    asked = extracting(lambda filename: {"status": "failed", "accepted": 0, "rejected": 0, "access_denied": DENIED})
    with pytest.raises(SystemExit) as stopped:
        extract_all.main([])
    assert asked == ["a.txt"]  # b.txt is left as it was, for the run after the fix
    assert f"model access denied ({DENIED})" in str(stopped.value.code)
    assert "AI Studio's billing" in str(stopped.value.code)


def test_a_document_that_fails_otherwise_doesnt_stop_the_others(extracting):
    asked = extracting(lambda filename: {"status": "failed", "accepted": 0, "rejected": 0})
    with pytest.raises(SystemExit) as stopped:
        extract_all.main([])
    assert asked == ["a.txt", "b.txt"]
    assert stopped.value.code == 1  # some failed: running it again tries them again


def test_a_run_where_every_document_is_extracted_ends_cleanly(extracting):
    asked = extracting(lambda filename: {"status": "done", "accepted": 2, "rejected": 0})
    extract_all.main([])
    assert asked == ["a.txt", "b.txt"]
