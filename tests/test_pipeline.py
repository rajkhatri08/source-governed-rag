import json
import logging
import re
from datetime import date
from types import SimpleNamespace

import httpx
import pytest
from google import genai
from google.genai import errors
from sqlalchemy.exc import OperationalError

import pipeline
from extract import EXTRACTOR_VERSION
from fakes import FakeCollection, fake_gemini, reply_with, reply_with_claims
from govern import RELEVANCE_CUTOFF
from retrieve import EMBEDDING_MODEL, content_hash, make_chunk_id, new_index

TODAY = date(2026, 11, 18)
GDPR = {"filename": "gdpr_ch3.txt", "owner": "Legal & Compliance", "version": "2016/679",
        "approved": True, "review_date": "2027-05-25"}  # its row, as startup reads it
TEXTS = [
    "Art. 33 GDPR | Notification of a personal data breach | 1. … not later than 72 hours after …",
    "Art. 17 GDPR | Right to erasure | 3. Paragraphs 1 and 2 shall not apply …",
]
IDS, METAS = pipeline.chunk_ids_and_metadata("gdpr_ch3.txt", TEXTS)
RETENTION_TEXTS = ["Section 1. Scope", "Section 2. Breach Notification", "Section 3. Access Requests"]
RETENTION_IDS, RETENTION_METAS = pipeline.chunk_ids_and_metadata("retention_policy_v1.txt", RETENTION_TEXTS)
DRAFT_TEXT = "Section 3. AI-system breaches are reported to the supervisory authority within 24 hours."
(DRAFT_ID,), (DRAFT_META,) = pipeline.chunk_ids_and_metadata("draft_ai_policy.txt", [DRAFT_TEXT])


class Documents:
    """Stands in for the documents and obligations tables: each document's governance by filename, each chunk's stored
    claims by chunk id (P2.4), and every read made of them.

    A test changes a document's state by changing `rows`, as an approve, a revoke or a retire changes its row. No chunk
    has a claim unless a test stores some in `claims`.
    """

    def __init__(self):
        self.rows = {
            "gdpr_ch3.txt": {"approved": True, "retired": False, "review_date": "2027-05-25", "doc_type": "regulation",
                             "injection_flags": []},
            "retention_policy_v1.txt": {"approved": True, "retired": False, "review_date": "2023-01-15",  # past
                                        "doc_type": "internal_policy", "injection_flags": []},
            "draft_ai_policy.txt": {"approved": False, "retired": False, "review_date": "2027-12-31",
                                    "doc_type": "internal_policy", "injection_flags": []},
        }
        self.claims = {}
        self.reads = []
        self.claim_reads = []

    def read_governance(self, filenames: list[str]) -> dict[str, dict]:
        self.reads.append(filenames)
        return {name: dict(self.rows[name]) for name in filenames if name in self.rows}

    def read_chunk_obligations(self, chunk_ids: list[str], version: str) -> dict[str, list[dict]]:
        self.claim_reads.append((chunk_ids, version))
        return {chunk_id: [dict(claim) for claim in self.claims[chunk_id]] for chunk_id in chunk_ids
                if chunk_id in self.claims}


@pytest.fixture(autouse=True)
def documents(monkeypatch) -> Documents:
    """Replaces the governance read and the claims read in every test here: no database."""
    table = Documents()
    monkeypatch.setattr(pipeline, "read_governance", table.read_governance)
    monkeypatch.setattr(pipeline, "read_chunk_obligations", table.read_chunk_obligations)
    return table


@pytest.fixture
def logged(monkeypatch) -> list[dict]:
    """Replaces the audit write for one test: each row is recorded in this list instead of the database."""
    rows = []
    monkeypatch.setattr(pipeline, "log_query_db", lambda question, **row: rows.append(row))
    return rows


def no_model(client, question: str, sources: list[tuple[str, str]]) -> str:
    raise AssertionError("the model must not be called")


def answers(reply: str):
    """A stand-in for generate_answer that always replies `reply`."""
    return lambda client, question, sources: reply


def answers_recording(reply: str, sent: list[list[tuple[str, str]]]):
    """Like answers(reply), and records in `sent` the sources the model was given: each chunk's text and standing."""
    def generate(client, question: str, sources: list[tuple[str, str]]) -> str:
        sent.append(sources)
        return reply
    return generate


def test_with_no_chunk_under_the_cutoff_the_model_is_not_asked_and_no_distance_is_logged(logged, documents):
    collection = FakeCollection([(TEXTS[1], IDS[1], 1.3, METAS[1])])
    result = pipeline.answer_question("Who is our DPO?", collection, None, today=TODAY, generate=no_model)
    assert result["tier"] == "BRONZE"
    assert (result["sources"], result["headings"]) == ([], [])
    assert result["refused"] is True
    assert result["timings_ms"]["generation"] is None  # not 0: the model wasn't asked
    assert result["timings_ms"]["governance"] is None  # nothing to read governance for
    assert (result["conflicts"], result["timings_ms"]["conflicts"]) == ([], None)  # nor claims to compare
    assert (documents.reads, documents.claim_reads) == ([], [])
    assert logged == [{"answer": "No sufficiently relevant source found.", "tier": "BRONZE",
                       "reason": "no relevant source in the corpus", "chunks": [], "warnings": [], "conflicts": []}]


def test_the_audit_row_names_exactly_the_chunks_that_passed_the_filter_with_the_state_used(logged):
    collection = FakeCollection([(TEXTS[0], IDS[0], 0.785, METAS[0]), (TEXTS[1], IDS[1], 1.3, METAS[1])])
    result = pipeline.answer_question("How fast must a breach be reported?", collection, None, today=TODAY,
                                      generate=answers("Within 72 hours."))
    assert result["sources"] == [IDS[0]]
    assert result["refused"] is False
    assert logged[0]["answer"] == "Within 72 hours."
    # approved and review_date: the state the tier was decided from, so the row shows which state that was
    assert logged[0]["chunks"] == [{"chunk_id": IDS[0], "source": "gdpr_ch3.txt",
                                    "content_hash": content_hash(TEXTS[0]), "distance": 0.785,
                                    "approved": True, "review_date": "2027-05-25", "heading": "Art. 33 GDPR"}]


def test_each_source_comes_with_its_heading_in_the_reply_and_in_the_audit_row(logged):
    """From the final ship: the heading each source starts with, in the sources' own order, and None for a chunk without
    one (here, one packed line by line), so the dashboard can show "[3] gdpr_ch3.txt · Art. 33 GDPR"."""
    packed = "Notify the supervisory authority within 72 hours."
    (packed_id,), (packed_meta,) = pipeline.chunk_ids_and_metadata("gdpr_ch3.txt", [packed])
    collection = FakeCollection([(RETENTION_TEXTS[1], RETENTION_IDS[1], 0.6, RETENTION_METAS[1]),
                                 (packed, packed_id, 0.65, packed_meta),
                                 (TEXTS[0], IDS[0], 0.7, METAS[0])])
    result = pipeline.answer_question("How fast must a breach be reported?", collection, None, today=TODAY,
                                      generate=answers("Within 72 hours [3]."))
    assert result["sources"] == [RETENTION_IDS[1], packed_id, IDS[0]]
    assert result["headings"] == ["Section 2. Breach Notification", None, "Art. 33 GDPR"]
    assert [chunk["heading"] for chunk in logged[0]["chunks"]] == result["headings"]


def test_a_refusal_shows_a_fixed_answer_in_the_response_and_in_the_audit_row(logged):
    collection = FakeCollection([(TEXTS[0], IDS[0], 0.9, METAS[0])])
    result = pipeline.answer_question("What is the maximum fine?", collection, None, today=TODAY,
                                      generate=answers("NO_ANSWER_IN_CONTEXT. The context covers deadlines only."))
    assert result["refused"] is True
    assert result["answer"] == pipeline.REFUSAL_ANSWER
    assert (result["tier"], result["reason"]) == ("BRONZE", "no answer found in the available sources")
    assert logged[0]["answer"] == pipeline.REFUSAL_ANSWER


def test_a_source_with_several_passing_chunks_is_warned_about_once(logged):
    collection = FakeCollection([(text, chunk_id, 1.0, meta)
                                 for text, chunk_id, meta in zip(RETENTION_TEXTS, RETENTION_IDS, RETENTION_METAS)])
    result = pipeline.answer_question("What does the retention policy say?", collection, None, today=TODAY,
                                      generate=answers("Records are kept for 6 years."))
    assert result["warnings"] == ["review overdue: retention_policy_v1.txt"]
    assert logged[0]["warnings"] == ["review overdue: retention_policy_v1.txt"]


def test_governance_is_read_once_per_question_for_the_documents_of_the_passing_chunks_only(logged, documents):
    collection = FakeCollection([(TEXTS[0], IDS[0], 0.785, METAS[0]), (TEXTS[1], IDS[1], 0.9, METAS[1]),
                                 (RETENTION_TEXTS[1], RETENTION_IDS[1], 1.3, RETENTION_METAS[1])])
    pipeline.answer_question("How fast must a breach be reported?", collection, None, today=TODAY,
                             generate=answers("Within 72 hours."))
    assert documents.reads == [["gdpr_ch3.txt"]]  # one read, GDPR named once, the retention policy not at all


def test_an_approval_or_a_revocation_counts_from_the_next_question_on_the_same_index(logged, documents):
    collection = FakeCollection([(TEXTS[0], IDS[0], 0.785, METAS[0])])  # never rebuilt: no restart

    def tier_and_reason() -> tuple[str, str]:
        result = pipeline.answer_question("How fast must a breach be reported?", collection, None, today=TODAY,
                                          generate=answers("Within 72 hours."))
        return result["tier"], result["reason"]

    assert tier_and_reason() == ("GOLD", "answered from an approved, current source")
    documents.rows["gdpr_ch3.txt"]["approved"] = False  # a revocation: Postgres changes, the index doesn't
    assert tier_and_reason() == ("BRONZE", "source not approved: gdpr_ch3.txt")
    documents.rows["gdpr_ch3.txt"]["approved"] = True  # approved again
    assert tier_and_reason() == ("GOLD", "answered from an approved, current source")


def test_a_retired_documents_chunk_is_not_used_anywhere_and_is_logged(logged, documents, caplog):
    documents.rows["retention_policy_v1.txt"]["retired"] = True  # as if its chunks were still in the index
    sent = []
    collection = FakeCollection([(RETENTION_TEXTS[1], RETENTION_IDS[1], 0.673, RETENTION_METAS[1]),
                                 (TEXTS[0], IDS[0], 0.837, METAS[0])])
    result = pipeline.answer_question("How fast must a breach be reported?", collection, None, today=TODAY,
                                      generate=answers_recording("Within 72 hours.", sent))
    assert sent == [[(TEXTS[0], "in_force")]]  # the model never saw the retired policy
    assert (result["sources"], result["distances"], result["warnings"]) == ([IDS[0]], [0.837], [])
    assert (result["tier"], result["reason"]) == ("GOLD", "answered from an approved, current source")
    assert [chunk["chunk_id"] for chunk in logged[0]["chunks"]] == [IDS[0]]
    assert f"{RETENTION_IDS[1]!r} is in the index, but its document is retired: not used" in caplog.text


def test_if_every_passing_chunk_is_from_a_retired_document_the_model_is_not_asked(logged, documents):
    documents.rows["gdpr_ch3.txt"]["retired"] = True
    collection = FakeCollection([(TEXTS[0], IDS[0], 0.785, METAS[0])])
    result = pipeline.answer_question("How fast must a breach be reported?", collection, None, today=TODAY,
                                      generate=no_model)
    assert (result["tier"], result["reason"], result["sources"]) == ("BRONZE", "no relevant source in the corpus", [])
    assert result["timings_ms"]["generation"] is None
    assert isinstance(result["timings_ms"]["governance"], int)  # the read was made
    assert (result["conflicts"], result["timings_ms"]["conflicts"], documents.claim_reads) == ([], None, [])
    assert logged[0]["chunks"] == []


def test_a_chunk_whose_document_has_no_row_counts_as_unapproved_and_is_logged(logged, documents, caplog):
    del documents.rows["gdpr_ch3.txt"]
    collection = FakeCollection([(TEXTS[0], IDS[0], 0.785, METAS[0])])
    result = pipeline.answer_question("How fast must a breach be reported?", collection, None, today=TODAY,
                                      generate=answers("Within 72 hours."))
    assert (result["tier"], result["reason"]) == ("BRONZE", "source not approved: gdpr_ch3.txt")
    assert result["warnings"] == ["no valid review date: gdpr_ch3.txt", "unapproved source: gdpr_ch3.txt"]
    assert (logged[0]["chunks"][0]["approved"], logged[0]["chunks"][0]["review_date"]) == (None, None)
    assert f"{IDS[0]!r} is in the index, but its document has no row: counted as unapproved" in caplog.text


def test_a_flagged_documents_chunk_gives_the_answer_a_warning_and_leaves_its_tier(logged, documents):
    """From P3.1: the governance read brings each document's injection flags; the warning is audited too."""
    documents.rows["gdpr_ch3.txt"]["injection_flags"] = ["ignores_instructions"]
    collection = FakeCollection([(TEXTS[0], IDS[0], 0.785, METAS[0])])
    result = pipeline.answer_question("How fast must a breach be reported?", collection, None, today=TODAY,
                                      generate=answers("Within 72 hours."))
    assert result["warnings"] == logged[0]["warnings"] == ["instruction-like text in source: gdpr_ch3.txt"]
    assert (result["tier"], result["reason"]) == ("GOLD", "answered from an approved, current source")


@pytest.mark.parametrize("column, tier, reason", [
    ("approved", "BRONZE", "source not approved: gdpr_ch3.txt"),
    ("review_date", "SILVER", "source has no valid review date, so it counts as past review: gdpr_ch3.txt"),
])
def test_a_null_approval_or_review_date_in_postgres_fails_closed(logged, documents, column, tier, reason):
    documents.rows["gdpr_ch3.txt"][column] = None  # a NULL in Postgres reaches the tier rules as None
    collection = FakeCollection([(TEXTS[0], IDS[0], 0.785, METAS[0])])
    result = pipeline.answer_question("How fast must a breach be reported?", collection, None, today=TODAY,
                                      generate=answers("Within 72 hours."))
    assert (result["tier"], result["reason"]) == (tier, reason)


def test_a_chunk_exactly_at_the_cutoff_takes_no_part_in_the_answer(logged, documents):
    # The filter keeps distances strictly below the cutoff: an unapproved source at exactly 1.2 can't veto
    sent = []
    collection = FakeCollection([(TEXTS[0], IDS[0], 0.8, METAS[0]),
                                 (DRAFT_TEXT, DRAFT_ID, RELEVANCE_CUTOFF, DRAFT_META)])
    result = pipeline.answer_question("How fast must a breach be reported?", collection, None, today=TODAY,
                                      generate=answers_recording("Within 72 hours.", sent))
    assert (result["tier"], result["sources"]) == ("GOLD", [IDS[0]])
    assert sent == [[(TEXTS[0], "in_force")]]
    assert documents.reads == [["gdpr_ch3.txt"]]  # the draft's state isn't even read


def test_each_source_goes_to_the_model_with_its_standing_as_code_decides_it(logged, documents):
    """From P3.1: in force, review overdue or draft, from this question's governance read, so a change counts from the
    next question. A document without a row is a draft (fail closed)."""
    sent = []
    collection = FakeCollection([(TEXTS[0], IDS[0], 0.7, METAS[0]),
                                 (RETENTION_TEXTS[1], RETENTION_IDS[1], 0.8, RETENTION_METAS[1]),
                                 (DRAFT_TEXT, DRAFT_ID, 0.9, DRAFT_META)])

    def ask() -> list[tuple[str, str]]:
        pipeline.answer_question("How fast must a breach be reported?", collection, None, today=TODAY,
                                 generate=answers_recording("Within 72 hours.", sent))
        return [standing for _text, standing in sent[-1]]

    assert sent == [] and ask() == ["in_force", "review_overdue", "draft"]
    assert [text for text, _standing in sent[0]] == [TEXTS[0], RETENTION_TEXTS[1], DRAFT_TEXT]
    documents.rows["draft_ai_policy.txt"]["approved"] = True  # approved; its review date is 2027-12-31
    assert ask() == ["in_force", "review_overdue", "in_force"]
    del documents.rows["gdpr_ch3.txt"]
    assert ask() == ["draft", "review_overdue", "in_force"]


def test_the_model_is_sent_each_source_in_its_tag_with_its_status_in_words(logged, documents):
    """Through the real generate_answer and SDK: what Gemini receives (P3.1)."""
    prompts = []

    def respond(request: httpx.Request) -> httpx.Response:
        prompts.append(json.loads(request.content)["contents"][0]["parts"][0]["text"])
        return reply_with("Within 72 hours.")

    collection = FakeCollection([(TEXTS[0], IDS[0], 0.7, METAS[0]), (DRAFT_TEXT, DRAFT_ID, 0.9, DRAFT_META)])
    pipeline.answer_question("How fast must a breach be reported?", collection, fake_gemini(respond), today=TODAY)
    assert (f'<source id="1" status="in force">\n{TEXTS[0]}\n</source>\n\n'
            f'<source id="2" status="not approved">\n{DRAFT_TEXT}\n</source>') in prompts[0]
    assert prompts[0].endswith("Question: How fast must a breach be reported?\n\nAnswer:")


def test_a_sources_number_in_the_prompt_is_its_place_in_the_reply_and_in_the_audit_row(logged, documents):
    """From P3.2: the prompt's <source id="N"> is the reply's sources[N-1] and the audit row's chunks[N-1], so the
    dashboard's numbered list matches an answer's [N]. A retired document's chunk, dropped first, takes no number."""
    prompts = []

    def respond(request: httpx.Request) -> httpx.Response:
        prompts.append(json.loads(request.content)["contents"][0]["parts"][0]["text"])
        return reply_with("Within 72 hours [2].")

    documents.rows["draft_ai_policy.txt"]["retired"] = True
    id_of = {RETENTION_TEXTS[1]: RETENTION_IDS[1], DRAFT_TEXT: DRAFT_ID, TEXTS[0]: IDS[0], TEXTS[1]: IDS[1]}
    collection = FakeCollection([(RETENTION_TEXTS[1], RETENTION_IDS[1], 0.6, RETENTION_METAS[1]),
                                 (DRAFT_TEXT, DRAFT_ID, 0.65, DRAFT_META),
                                 (TEXTS[0], IDS[0], 0.7, METAS[0]),
                                 (TEXTS[1], IDS[1], 0.9, METAS[1])])
    result = pipeline.answer_question("How fast must a breach be reported?", collection, fake_gemini(respond),
                                      today=TODAY)
    numbered = re.findall(r'<source id="(\d+)" status="[^"]+">\n(.*?)\n</source>', prompts[0], re.DOTALL)
    assert [number for number, _text in numbered] == ["1", "2", "3"]
    in_prompt = [id_of[text] for _number, text in numbered]
    assert in_prompt == result["sources"] == [chunk["chunk_id"] for chunk in logged[0]["chunks"]]
    assert in_prompt == [RETENTION_IDS[1], IDS[0], IDS[1]]  # the retired draft took no number


def test_if_governance_cant_be_read_the_model_is_not_asked_and_nothing_is_audited(logged, monkeypatch):
    def unreachable(filenames):
        raise OperationalError("SELECT ...", {}, Exception("connection refused"))

    monkeypatch.setattr(pipeline, "read_governance", unreachable)
    collection = FakeCollection([(TEXTS[0], IDS[0], 0.785, METAS[0])])
    with pytest.raises(OperationalError):  # the API's 500: no answer without its governance
        pipeline.answer_question("How fast must a breach be reported?", collection, None, today=TODAY,
                                 generate=no_model)
    assert logged == []


def test_timings_cover_each_step_in_whole_milliseconds(logged):
    collection = FakeCollection([(TEXTS[0], IDS[0], 0.785, METAS[0])])
    result = pipeline.answer_question("How fast must a breach be reported?", collection, None, today=TODAY,
                                      generate=answers("Within 72 hours."))
    timings = result["timings_ms"]
    assert list(timings) == ["retrieval", "governance", "conflicts", "generation", "audit_write", "total"]
    assert all(isinstance(ms, int) and ms >= 0 for ms in timings.values())


def test_the_question_is_embedded_once_and_the_index_searched_by_its_vector(logged, monkeypatch):
    embedded = []

    def embed_question(question: str) -> list[float]:
        embedded.append(question)
        return [0.5, 0.25]

    monkeypatch.setattr(pipeline, "embed_question", embed_question)
    collection = FakeCollection([(TEXTS[0], IDS[0], 0.785, METAS[0])])
    pipeline.answer_question("How fast must a breach be reported?", collection, None, today=TODAY,
                             generate=answers("Within 72 hours."))
    assert embedded == ["How fast must a breach be reported?"]
    assert collection.queried_with == [[0.5, 0.25]]


def test_the_log_line_splits_retrieval_into_embedding_and_searching_and_never_names_the_question(logged, caplog):
    collection = FakeCollection([(TEXTS[0], IDS[0], 0.785, METAS[0])])
    with caplog.at_level(logging.INFO, logger="pipeline"):
        pipeline.answer_question("How fast must a breach be reported?", collection, None, today=TODAY,
                                 generate=answers("Within 72 hours."))
    [line] = [record.getMessage() for record in caplog.records if record.getMessage().startswith("answered:")]
    assert re.search(r"; retrieval: embedding the question \d+ ms, searching the index \d+ ms$", line)
    assert "breach" not in line


def test_a_bug_while_answering_is_not_reported_as_model_unavailable(logged):
    def broken(client, question, sources):
        raise TypeError("a bug in our own code")

    collection = FakeCollection([(TEXTS[0], IDS[0], 0.785, METAS[0])])
    with pytest.raises(TypeError):
        pipeline.answer_question("How fast must a breach be reported?", collection, None, today=TODAY,
                                 generate=broken)
    assert logged == []


# Conflicts (P2.4): the stored claims of the chunks an answer may use, compared by govern.compare_obligations.

# Claims as read_chunk_obligations gives them
GDPR_72_HOURS = {"topic": "breach_notification", "obligation": "Notify the supervisory authority of a breach",
                 "recipient": "the supervisory authority", "value": 72, "unit": "hours", "hours": 72,
                 "quote": "not later than 72 hours after"}
GDPR_UNDUE_DELAY = {**GDPR_72_HOURS, "value": None, "unit": None, "hours": None, "quote": "without undue delay"}
RETENTION_30_DAYS = {"topic": "breach_notification", "obligation": "Notify the DPO of a breach",
                     "recipient": "Data Protection Officer", "value": 30, "unit": "days", "hours": 720,
                     "quote": "The Data Protection Officer must be notified within 30 days of discovery"}


def breach_sources() -> FakeCollection:
    """GDPR's Art. 33 and the retention policy's breach section, both under the cutoff."""
    return FakeCollection([(TEXTS[0], IDS[0], 0.743, METAS[0]),
                           (RETENTION_TEXTS[1], RETENTION_IDS[1], 0.818, RETENTION_METAS[1])])


def ask_about_breaches(collection: FakeCollection, generate=answers("Within 72 hours.")) -> dict:
    return pipeline.answer_question("How fast must a breach be reported?", collection, None, today=TODAY,
                                    generate=generate)


def test_sources_that_disagree_give_a_report_beside_the_tier_and_the_same_one_in_the_audit_row(logged, documents):
    documents.claims = {IDS[0]: [GDPR_72_HOURS], RETENTION_IDS[1]: [RETENTION_30_DAYS]}
    result = ask_about_breaches(breach_sources())
    [report] = result["conflicts"]
    assert (report["topic"], report["status"]) == ("breach_notification", "GAP")
    assert (report["floor"]["source"], report["floor"]["chunk_id"], report["floor"]["hours"]) == (
        "gdpr_ch3.txt", IDS[0], 72)
    assert (report["floor"]["heading"], report["policies"][0]["requirement"]["heading"]) == (
        "Art. 33 GDPR", "Section 2. Breach Notification")  # from P2.5
    assert [(policy["source"], policy["governance"], policy["verdict"]) for policy in report["policies"]] == [
        ("retention_policy_v1.txt", "review_overdue", "gap")]
    assert logged[0]["conflicts"] == result["conflicts"]
    assert isinstance(result["timings_ms"]["conflicts"], int)


def test_conflicts_never_change_the_tier_its_reason_or_the_warnings(logged, documents):
    without_claims = ask_about_breaches(breach_sources())
    documents.claims = {IDS[0]: [GDPR_72_HOURS], RETENTION_IDS[1]: [RETENTION_30_DAYS]}
    with_claims = ask_about_breaches(breach_sources())
    assert (without_claims["conflicts"], [report["status"] for report in with_claims["conflicts"]]) == ([], ["GAP"])
    assert (with_claims["tier"], with_claims["reason"], with_claims["warnings"]) == (
        without_claims["tier"], without_claims["reason"], without_claims["warnings"])
    assert with_claims["tier"] == "SILVER"  # from the retention policy's review date, not from its gap


def test_claims_are_read_once_from_the_current_extractor_for_the_chunks_the_answer_may_use_only(logged, documents):
    documents.rows["retention_policy_v1.txt"]["retired"] = True  # its chunk is still in the index
    collection = FakeCollection([(TEXTS[0], IDS[0], 0.785, METAS[0]),
                                 (RETENTION_TEXTS[1], RETENTION_IDS[1], 0.9, RETENTION_METAS[1]),
                                 (DRAFT_TEXT, DRAFT_ID, RELEVANCE_CUTOFF, DRAFT_META)])
    ask_about_breaches(collection)
    # Not the retired document's chunk, and not the draft's, exactly at the cutoff: one filter, applied once
    assert documents.claim_reads == [([IDS[0]], EXTRACTOR_VERSION)]


def test_a_refused_answer_still_carries_the_conflicts_of_its_sources(logged, documents):
    documents.claims = {IDS[0]: [GDPR_72_HOURS], RETENTION_IDS[1]: [RETENTION_30_DAYS]}
    result = ask_about_breaches(breach_sources(), generate=answers("NO_ANSWER_IN_CONTEXT"))
    assert result["refused"] is True
    assert [report["status"] for report in result["conflicts"]] == ["GAP"]  # the sources disagree all the same


def test_only_a_document_whose_type_is_regulation_sets_the_floor(logged, documents):
    documents.claims = {IDS[0]: [GDPR_72_HOURS], RETENTION_IDS[1]: [RETENTION_30_DAYS]}
    documents.rows["gdpr_ch3.txt"]["doc_type"] = "internal_policy"  # as if it had never been made a regulation
    [report] = ask_about_breaches(breach_sources())["conflicts"]
    assert (report["floor"], report["regulations"], report["status"]) == (None, [], "POLICY_CONFLICT")


def test_if_the_claims_cant_be_read_the_model_is_not_asked_and_nothing_is_audited(logged, monkeypatch):
    def unreachable(chunk_ids, version):
        raise OperationalError("SELECT ...", {}, Exception("connection refused"))

    monkeypatch.setattr(pipeline, "read_chunk_obligations", unreachable)
    with pytest.raises(OperationalError):  # the API's 500, rather than an answer that claims nothing disagrees
        ask_about_breaches(breach_sources(), generate=no_model)
    assert logged == []


def test_the_claims_compared_follow_retrieval_order_each_with_its_chunks_source_id_and_heading():
    chunks = [{"chunk_id": RETENTION_IDS[1], "source": "retention_policy_v1.txt", "text": RETENTION_TEXTS[1]},
              {"chunk_id": IDS[0], "source": "gdpr_ch3.txt", "text": TEXTS[0]},
              {"chunk_id": IDS[1], "source": "gdpr_ch3.txt", "text": TEXTS[1]}]
    stored = {IDS[0]: [GDPR_UNDUE_DELAY, GDPR_72_HOURS], RETENTION_IDS[1]: [RETENTION_30_DAYS]}
    section, article = "Section 2. Breach Notification", "Art. 33 GDPR"  # from P2.5, for the compliance check
    assert pipeline.chunk_claims(chunks, stored) == [  # IDS[1] has no claim
        {"source": "retention_policy_v1.txt", "chunk_id": RETENTION_IDS[1], "heading": section, **RETENTION_30_DAYS},
        {"source": "gdpr_ch3.txt", "chunk_id": IDS[0], "heading": article, **GDPR_UNDUE_DELAY},
        {"source": "gdpr_ch3.txt", "chunk_id": IDS[0], "heading": article, **GDPR_72_HOURS}]


def test_the_reports_come_in_the_order_of_each_topics_closest_passage(logged, documents):
    """So the dashboard's first card is the topic whose passage matched the question best, with no sorting (P2.5)."""
    one_month = {**GDPR_72_HOURS, "topic": "data_subject_request", "recipient": "the data subject", "value": 1,
                 "unit": "month", "hours": 720, "quote": "within one month of receipt of the request"}
    sixty_days = {**RETENTION_30_DAYS, "topic": "data_subject_request", "recipient": None, "value": 60,
                  "unit": "days", "hours": 1440, "quote": "processed within 60 days of receipt"}
    documents.claims = {IDS[0]: [GDPR_72_HOURS], RETENTION_IDS[1]: [RETENTION_30_DAYS], IDS[1]: [one_month],
                        RETENTION_IDS[2]: [sixty_days]}
    access = [(RETENTION_TEXTS[2], RETENTION_IDS[2], RETENTION_METAS[2]), (TEXTS[1], IDS[1], METAS[1])]
    breach = [(TEXTS[0], IDS[0], METAS[0]), (RETENTION_TEXTS[1], RETENTION_IDS[1], RETENTION_METAS[1])]

    def topics(passages: list[tuple]) -> list[str]:
        ranked = FakeCollection([(text, chunk_id, 0.6 + rank / 10, meta)
                                 for rank, (text, chunk_id, meta) in enumerate(passages)])
        return [report["topic"] for report in ask_about_breaches(ranked)["conflicts"]]

    assert topics(access + breach) == ["data_subject_request", "breach_notification"]
    assert topics(breach + access) == ["breach_notification", "data_subject_request"]


def test_the_log_line_gives_each_topics_status_and_never_a_quote(logged, documents, caplog):
    documents.claims = {IDS[0]: [GDPR_72_HOURS], RETENTION_IDS[1]: [RETENTION_30_DAYS]}
    with caplog.at_level(logging.INFO, logger="pipeline"):
        ask_about_breaches(breach_sources())
    [line] = [record.getMessage() for record in caplog.records if record.getMessage().startswith("answered:")]
    assert ", conflicts {'breach_notification': 'GAP'}, timings_ms {" in line
    assert GDPR_72_HOURS["quote"] not in line and RETENTION_30_DAYS["quote"] not in line


def times_out(request: httpx.Request):
    raise httpx.ReadTimeout("timed out", request=request)


def cannot_connect(request: httpx.Request):
    raise httpx.ConnectError("connection refused", request=request)


def overloaded(request: httpx.Request) -> httpx.Response:
    return httpx.Response(503, json={"error": {"code": 503, "message": "overloaded", "status": "UNAVAILABLE"}})


def ask_breach_question(client: genai.Client) -> dict:
    """The breach question through answer_question with the real generate_answer and SDK, on `client`."""
    collection = FakeCollection([(TEXTS[0], IDS[0], 0.785, METAS[0])])
    return pipeline.answer_question("How fast must a breach be reported?", collection, client, today=TODAY)


def test_each_model_call_has_a_one_minute_timeout(logged):
    timeouts = []

    def respond(request: httpx.Request) -> httpx.Response:
        timeouts.append(request.extensions["timeout"])
        return reply_with("Within 72 hours.")

    assert ask_breach_question(fake_gemini(respond))["answer"] == "Within 72 hours."
    assert timeouts == [{"connect": 60.0, "read": 60.0, "write": 60.0, "pool": 60.0}]


@pytest.mark.parametrize("respond", [times_out, cannot_connect, overloaded])
def test_a_timeout_a_lost_connection_or_an_overloaded_model_is_model_unavailable(logged, respond):
    with pytest.raises(pipeline.ModelUnavailable):
        ask_breach_question(fake_gemini(respond))
    assert logged == []


def test_a_rejected_request_is_a_fault_to_fix_not_an_outage(logged):
    """Our own request wrong: a 400 INVALID_ARGUMENT that isn't about the key. It propagates, so the API answers 500."""
    def rejected(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {"code": 400, "message": "Invalid JSON payload received.",
                                                   "status": "INVALID_ARGUMENT"}})

    with pytest.raises(errors.APIError) as raised:
        ask_breach_question(fake_gemini(rejected))
    assert raised.value.code == 400
    assert logged == []


# From Ship 3.1: Google rejecting this server's access (pipeline.access_denied)
def google_error(code: int, status: str, message: str, details: list | None = None):
    """A stand-in for Gemini that answers every request with this error, as Google writes one."""
    body = {"error": {"code": code, "message": message, "status": status}}
    if details is not None:
        body["error"]["details"] = details
    return lambda request: httpx.Response(code, json=body)


# What Google sent for a made-up key on 5 Dec (no real key involved), as the SDK received it
API_KEY_INVALID = [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "API_KEY_INVALID",
                    "domain": "googleapis.com", "metadata": {"service": "generativelanguage.googleapis.com"}},
                   {"@type": "type.googleapis.com/google.rpc.LocalizedMessage", "locale": "en-US",
                    "message": "API key not valid. Please pass a valid API key."}]
CREDITS = ("Your prepayment credits are depleted. Please go to AI Studio at https://ai.studio/projects to manage your "
           "project and billing.")


@pytest.mark.parametrize("code, status, message, details", [
    (400, "FAILED_PRECONDITION", "User location is not supported for the API use.", None),  # Ship 3, Singapore
    (400, "INVALID_ARGUMENT", "API key not valid. Please pass a valid API key.", API_KEY_INVALID),
    (401, "UNAUTHENTICATED", "Request had invalid authentication credentials.", None),
    (402, "RESOURCE_EXHAUSTED", CREDITS, None),  # P3.2b's 103rd call, 5 Dec
    (403, "PERMISSION_DENIED", "Permission denied on resource project.", None),
    (404, "NOT_FOUND", "models/gemini-x is not found for API version v1beta.", None),
    (429, "RESOURCE_EXHAUSTED", CREDITS, None),  # used-up credits sent as a 429, as developers have reported
])
def test_google_rejecting_this_servers_access_is_model_access_denied_in_its_own_words(logged, code, status, message,
                                                                                      details):
    with pytest.raises(pipeline.ModelAccessDenied) as raised:
        ask_breach_question(fake_gemini(google_error(code, status, message, details)))
    assert str(raised.value) == f"{code} {status} {message}"
    assert raised.value.__cause__ is None  # the SDK's own text, Google's whole response, stays out of any traceback
    assert logged == []  # no audit row: the model is asked before the audit write


def test_a_429_that_is_the_rate_limit_stays_a_busy_model():
    rate_limited = google_error(429, "RESOURCE_EXHAUSTED", "Resource has been exhausted (e.g. check quota).")
    with pytest.raises(pipeline.ModelUnavailable):
        ask_breach_question(fake_gemini(rate_limited))


def test_a_key_quoted_in_googles_message_never_reaches_the_error(logged):
    key = "AIza" + "Q" * 35  # made up
    with pytest.raises(pipeline.ModelAccessDenied) as raised:
        ask_breach_question(fake_gemini(google_error(403, "PERMISSION_DENIED",
                                                     f"Consumer 'api_key:{key}' has been suspended.")))
    assert key not in str(raised.value)
    assert str(raised.value) == "403 PERMISSION_DENIED Consumer 'api_key:[key]' has been suspended."


@pytest.mark.parametrize("details", [
    None, "not JSON", [], {"error": "text"}, {"error": {"details": "text"}}, {"error": {"details": ["text"]}},
    {"error": {"details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": 5}]}},
    {"error": {"details": [{"reason": "API_KEY_INVALID"}]}},  # no @type: not an ErrorInfo
])
def test_reasons_read_from_details_of_another_shape_are_none_and_never_raise(details):
    assert pipeline.error_reasons(SimpleNamespace(details=details)) == set()


def test_the_reason_is_read_from_googles_error_info():
    assert pipeline.error_reasons(SimpleNamespace(details={"error": {"details": API_KEY_INVALID}})) == {
        "API_KEY_INVALID"}


@pytest.mark.parametrize("details", [None, "not a list", [{"@type": "type.googleapis.com/google.rpc.ErrorInfo",
                                                           "reason": 7}]])
def test_an_invalid_argument_without_a_readable_key_reason_falls_through_to_the_500_path(logged, details):
    with pytest.raises(errors.APIError) as raised:
        ask_breach_question(fake_gemini(google_error(400, "INVALID_ARGUMENT", "API key not valid", details)))
    assert raised.value.code == 400


def test_a_reply_without_text_is_a_refusal_never_an_empty_answer(logged):
    def blocked(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"candidates": [], "promptFeedback": {"blockReason": "SAFETY"}})

    result = ask_breach_question(fake_gemini(blocked))
    assert result["refused"] is True
    assert result["answer"] == pipeline.REFUSAL_ANSWER
    assert result["tier"] == "BRONZE"


class RecordingIndex:
    """Stands in for the Chroma collection at startup: records what each document adds, and can fail one."""

    def __init__(self, fail_for: str | None = None):
        self.added = {}
        self.embeddings = {}
        self.fail_for = fail_for

    def add(self, ids: list[str], documents: list[str], metadatas: list[dict], embeddings=None) -> None:
        source = metadatas[0]["source"]
        if source == self.fail_for:
            raise RuntimeError("embedding failed")
        self.added[source] = ids
        self.embeddings[source] = embeddings


FRESH = [9.0]  # what fake_embed gives every chunk: a vector computed now, not read from the database


@pytest.fixture(autouse=True)
def stored_vectors(monkeypatch) -> dict:
    """Stands in for document_chunks and the embedding model in every test here: no database, no model.

    Keys are (document id, model); values are {chunk_id: (content_hash, vector)}. Empty: nothing stored.
    """
    vectors = {}
    monkeypatch.setattr(pipeline, "read_stored_vectors",
                        lambda document_id, model: vectors.get((document_id, model), {}))
    monkeypatch.setattr(pipeline, "embed", lambda texts: [FRESH for _ in texts])
    monkeypatch.setattr(pipeline, "embed_question", lambda question: FRESH)  # a question's vector, for FakeCollection
    return vectors


def stored(filename: str, content: str | None, document_id: int = 1) -> dict:
    """A document as read_documents_to_index returns it."""
    return {**GDPR, "id": document_id, "filename": filename, "content": content}


def test_startup_with_no_documents_indexes_nothing_and_fails_nothing():
    assert pipeline.index_documents(RecordingIndex(), []) == ([], [])


def test_a_document_without_stored_text_is_reported_and_the_others_are_still_indexed():
    index = RecordingIndex()
    indexed, failed = pipeline.index_documents(index, [stored("lost.txt", None), stored("gdpr_ch3.txt", TEXTS[0])])
    assert indexed == ["gdpr_ch3.txt"]
    assert failed == [{"filename": "lost.txt", "reason": "no stored content"}]
    assert index.added == {"gdpr_ch3.txt": [make_chunk_id("gdpr_ch3.txt", 0, TEXTS[0])]}


def test_a_document_that_fails_to_index_is_reported_and_startup_goes_on():
    index = RecordingIndex(fail_for="bad.txt")
    indexed, failed = pipeline.index_documents(index, [stored("bad.txt", TEXTS[1]), stored("gdpr_ch3.txt", TEXTS[0])])
    assert indexed == ["gdpr_ch3.txt"]
    assert failed == [{"filename": "bad.txt", "reason": "indexing failed"}]


def test_a_document_whose_vectors_are_all_stored_is_indexed_with_them(stored_vectors):
    stored_vectors[(1, EMBEDDING_MODEL)] = {IDS[0]: (content_hash(TEXTS[0]), [0.5, 0.25])}
    index = RecordingIndex()
    assert pipeline.index_documents(index, [stored("gdpr_ch3.txt", TEXTS[0])]) == (["gdpr_ch3.txt"], [])
    assert index.embeddings["gdpr_ch3.txt"] == [[0.5, 0.25]]


def test_a_document_without_stored_vectors_is_embedded_again_and_says_so(caplog):
    index = RecordingIndex()
    assert pipeline.index_documents(index, [stored("gdpr_ch3.txt", TEXTS[0])]) == (["gdpr_ch3.txt"], [])
    assert index.embeddings["gdpr_ch3.txt"] == [FRESH]
    assert "re-embedding gdpr_ch3.txt" in caplog.text


@pytest.mark.parametrize("change", ["one chunk missing", "text changed", "another model"])
def test_vectors_that_dont_match_every_current_chunk_are_not_used(stored_vectors, change):
    """The document is embedded again, never indexed with a stale or partial set of vectors."""
    first, second = "Section 1. Scope", "Section 2. Retention"  # the two chunks of the document below
    ids = [make_chunk_id("policy.txt", 0, first), make_chunk_id("policy.txt", 1, second)]
    rows = {ids[0]: (content_hash(first), [0.5]), ids[1]: (content_hash(second), [0.25])}
    model = EMBEDDING_MODEL
    if change == "one chunk missing":
        del rows[ids[1]]
    elif change == "text changed":
        rows[ids[1]] = ("0" * 64, [0.25])  # the same id, but the full hash of some other text
    else:
        model = "an older model"
    stored_vectors[(1, model)] = rows
    index = RecordingIndex()
    pipeline.index_documents(index, [stored("policy.txt", f"{first}\n{second}")])
    assert index.added["policy.txt"] == ids
    assert index.embeddings["policy.txt"] == [FRESH, FRESH]  # the whole document embedded again


def test_if_the_stored_vectors_cant_be_read_the_document_is_embedded_and_still_indexed(monkeypatch):
    def unreadable(document_id, model):
        raise OperationalError("SELECT ...", {}, Exception("connection lost"))

    monkeypatch.setattr(pipeline, "read_stored_vectors", unreadable)
    index = RecordingIndex()
    assert pipeline.index_documents(index, [stored("gdpr_ch3.txt", TEXTS[0])]) == (["gdpr_ch3.txt"], [])
    assert index.embeddings["gdpr_ch3.txt"] == [FRESH]


def indexed_at_startup(**row_changes) -> dict:
    """GDPR's row, with these changes, indexed by startup into a real in-memory index.

    Returns its chunk's metadata as a search returns it, and fails if startup couldn't index the document.
    """
    collection = new_index()  # nothing is embedded or downloaded: the autouse fixture supplies the vector
    row = {**stored("gdpr_ch3.txt", TEXTS[0]), **row_changes}
    assert pipeline.index_documents(collection, [row]) == (["gdpr_ch3.txt"], [])
    return collection.query(query_embeddings=[FRESH], n_results=1)["metadatas"][0][0]


def test_a_row_whose_nullable_columns_are_all_null_still_indexes():
    """The index refuses None as a metadata value, and since P1.1 it holds no column that can be NULL.

    What the tier rules make of a NULL approval or review date: test_a_null_approval_or_review_date_in_postgres….
    """
    meta = indexed_at_startup(owner=None, version=None, approved=None, review_date=None)
    assert meta == {"source": "gdpr_ch3.txt", "chunk_index": 0, "content_hash": content_hash(TEXTS[0])}


def test_the_stored_rows_carry_the_same_ids_as_the_index():
    rows = pipeline.chunk_rows("gdpr_ch3.txt", TEXTS, [[0.5], [0.25]])
    assert [row["chunk_id"] for row in rows] == IDS
    assert rows[1] == {"chunk_id": IDS[1], "chunk_index": 1, "content_hash": content_hash(TEXTS[1]),
                       "chunk_text": TEXTS[1], "embedding": [0.25], "embedding_model": EMBEDDING_MODEL}


# extract_and_store (P2.2): the extraction at upload and in extract_all.py, with the database calls replaced.

POLICY = ["Retention Policy | Section 2. Breach Notification\nThe Data Protection Officer must be notified within "
          "30 days of discovery."]
KEPT = {"chunk": 0, "quote": "The Data Protection Officer must be notified within 30 days of discovery",
        "topic": "breach_notification", "obligation": "Notify the DPO of a breach",
        "recipient": "The Data Protection Officer", "value": 30, "unit": "days"}
INVENTED = {**KEPT, "quote": "the DPO must be told at once", "value": None, "unit": None, "recipient": None}


class Extractions:
    """Stands in for save_obligations and mark_extraction_failed: records each call; `save_fails` makes it raise."""

    def __init__(self):
        self.saved = []
        self.failed = []
        self.save_fails = False

    def save_obligations(self, document_id: int, rows: list[dict], version: str) -> bool:
        if self.save_fails:
            raise RuntimeError("a bug in the save")
        self.saved.append((document_id, rows, version))
        return True

    def mark_extraction_failed(self, document_id: int) -> None:
        self.failed.append(document_id)


@pytest.fixture
def extractions(monkeypatch) -> Extractions:
    store = Extractions()
    monkeypatch.setattr(pipeline, "save_obligations", store.save_obligations)
    monkeypatch.setattr(pipeline, "mark_extraction_failed", store.mark_extraction_failed)
    return store


def test_an_extraction_stores_only_the_claims_that_pass_with_their_chunks_id_and_hash(extractions):
    client = fake_gemini(lambda request: reply_with_claims([KEPT, INVENTED]))
    result = pipeline.extract_and_store(client, 41, "policy.txt", POLICY)
    assert result == {"status": "done", "accepted": 1, "rejected": 1}
    [(document_id, rows, version)] = extractions.saved
    assert (document_id, version) == (41, EXTRACTOR_VERSION)
    assert rows == [{"chunk_id": make_chunk_id("policy.txt", 0, POLICY[0]), "chunk_hash": content_hash(POLICY[0]),
                     "topic": "breach_notification", "obligation": "Notify the DPO of a breach",
                     "recipient": "The Data Protection Officer", "value": 30, "unit": "days", "hours": 720,
                     "quote": KEPT["quote"]}]
    assert extractions.failed == []


def test_a_document_without_obligations_is_still_marked_extracted(extractions):
    result = pipeline.extract_and_store(fake_gemini(lambda request: reply_with_claims([])), 41, "policy.txt", POLICY)
    assert result == {"status": "done", "accepted": 0, "rejected": 0}
    assert extractions.saved == [(41, [], EXTRACTOR_VERSION)]


def not_json(request: httpx.Request) -> httpx.Response:
    return reply_with("Here are the obligations: …")


def cut_off(request: httpx.Request) -> httpx.Response:
    return reply_with_claims([KEPT], finish_reason="MAX_TOKENS")


def bad_request(request: httpx.Request) -> httpx.Response:
    return httpx.Response(400, json={"error": {"code": 400, "message": "Invalid JSON payload received.",
                                               "status": "INVALID_ARGUMENT"}})


@pytest.mark.parametrize("respond", [times_out, cannot_connect, overloaded, not_json, cut_off, bad_request])
def test_a_failed_extraction_is_recorded_as_failed_and_never_raises(extractions, respond):
    result = pipeline.extract_and_store(fake_gemini(respond), 41, "policy.txt", POLICY)
    assert result == {"status": "failed", "accepted": 0, "rejected": 0}
    assert extractions.failed == [41]
    assert extractions.saved == []


def test_a_failure_to_store_is_a_failed_extraction_with_its_traceback_logged(extractions, caplog):
    extractions.save_fails = True
    result = pipeline.extract_and_store(fake_gemini(lambda request: reply_with_claims([KEPT])), 41, "policy.txt",
                                        POLICY)
    assert result["status"] == "failed"
    assert extractions.failed == [41]
    assert "RuntimeError: a bug in the save" in caplog.text


def test_if_recording_the_failure_fails_too_that_is_logged_and_still_nothing_raises(extractions, monkeypatch, caplog):
    def database_down(document_id: int) -> None:
        raise OperationalError("UPDATE documents …", {}, Exception("connection refused"))

    monkeypatch.setattr(pipeline, "mark_extraction_failed", database_down)
    result = pipeline.extract_and_store(fake_gemini(overloaded), 41, "policy.txt", POLICY)
    assert result["status"] == "failed"
    assert "stays unextracted" in caplog.text


def test_a_busy_model_is_retried_after_each_wait_and_nothing_else_is(extractions, monkeypatch):
    waits = []
    monkeypatch.setattr(pipeline.time, "sleep", waits.append)
    replies = [overloaded, overloaded, lambda request: reply_with_claims([KEPT])]
    client = fake_gemini(lambda request: replies.pop(0)(request))
    assert pipeline.extract_and_store(client, 41, "policy.txt", POLICY, retry_waits=[15, 30])["status"] == "done"
    assert waits == [15, 30]

    calls = []

    def rejected(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return bad_request(request)

    client = fake_gemini(rejected)
    assert pipeline.extract_and_store(client, 41, "policy.txt", POLICY, retry_waits=[15, 30])["status"] == "failed"
    assert len(calls) == 1  # a rejected request is a fault to fix: waiting wouldn't help


def test_an_extraction_refused_access_is_failed_with_its_reason_never_retried_and_logged_without_a_traceback(
        extractions, monkeypatch, caplog):
    """From Ship 3.1: the reason goes back to extract_all.py, which stops. The upload still answers 200."""
    waits, calls = [], []
    monkeypatch.setattr(pipeline.time, "sleep", waits.append)

    def denied(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return google_error(402, "RESOURCE_EXHAUSTED", CREDITS)(request)

    with caplog.at_level(logging.WARNING):
        result = pipeline.extract_and_store(fake_gemini(denied), 41, "policy.txt", POLICY, retry_waits=[15, 30])
    assert result == {"status": "failed", "accepted": 0, "rejected": 0,
                      "access_denied": f"402 RESOURCE_EXHAUSTED {CREDITS}"}
    assert (extractions.failed, extractions.saved) == ([41], [])
    assert (len(calls), waits) == (1, [])  # no wait fixes it
    assert "model access denied: 402 RESOURCE_EXHAUSTED Your prepayment credits are depleted." in caplog.text
    assert "Traceback" not in caplog.text


def test_an_upload_tries_once_and_gives_up_on_a_busy_model(extractions, monkeypatch):
    calls = []

    def busy(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return overloaded(request)

    monkeypatch.setattr(pipeline.time, "sleep", lambda seconds: pytest.fail("an upload must not wait"))
    assert pipeline.extract_and_store(fake_gemini(busy), 41, "policy.txt", POLICY)["status"] == "failed"
    assert len(calls) == 1


def test_the_extraction_log_gives_each_rejections_reason_and_the_counts_but_never_a_quote(extractions, caplog):
    with caplog.at_level(logging.INFO, logger="pipeline"):
        pipeline.extract_and_store(fake_gemini(lambda request: reply_with_claims([KEPT, INVENTED])), 41, "policy.txt",
                                   POLICY)
    assert "rejected a claim: quote not in its chunk (chunk 0, topic 'breach_notification'" in caplog.text
    assert ("extracted 'policy.txt': 1 obligations kept, 1 rejected {'quote not in its chunk': 1}" in caplog.text)
    assert "tokens {'prompt': 100, 'reply': 20, 'thinking': 30}; finish reason STOP" in caplog.text
    assert KEPT["quote"] not in caplog.text and INVENTED["quote"] not in caplog.text
