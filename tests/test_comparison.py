"""The comparison of an answer's obligations (govern.compare_obligations, P2.3): pure, no model, no database.

The corpus cases use the claims P2.2 actually extracted from the seed documents (run 1 of its measurement), under the
eval database's fixed governance: from P2.4, the very claims the eval database is seeded with (evals/eval_claims.py).
The synthetic cases build their own claims.
"""
import copy
import json
from datetime import date
from pathlib import Path

import pytest

from evals.eval_claims import committed_claims, committed_fixture_claims
from evals.questions_v2 import ACCESS_CONFLICT, AUTOMATED_CONFLICT, BREACH_CONFLICT
from evals.scoring import FLOOR_HOURS
from extract import hours_for, verify_claims
from govern import compare_obligations, recipient_name
from ingest import chunk_document
from upload import extract_text

TODAY = date(2026, 11, 18)  # the eval's fixed date
FUTURE = "2027-12-31"
PAST = "2023-01-15"
DOCUMENTS = Path(__file__).resolve().parent.parent / "documents"


def state(approved=True, review_date=FUTURE, doc_type="internal_policy", retired=False) -> dict:
    """A document's governance as read_governance gives it, with the type P2.4 adds."""
    return {"approved": approved, "retired": retired, "review_date": review_date, "doc_type": doc_type}


REGULATION = state(doc_type="regulation")
# The eval database's fixed state (evals/seed_eval_db.py). The security and vendor policies aren't in it: they are
# approved internal policies here, and each is the only source on its topic anyway.
EVAL_GOVERNANCE = {
    "gdpr_ch3.txt": state(review_date="2027-05-25", doc_type="regulation"),
    "retention_policy_v1.txt": state(review_date=PAST),  # approved, past its review date
    "draft_ai_policy.txt": state(approved=False),
    "security_policy_v1.txt": state(),
    "vendor_policy_v1.txt": state(),
}


def extracted_claims() -> list[dict]:
    """Every claim P2.2 kept from the five seed documents (run 1), each with its source, as answer_question loads them.

    The chunk id here is the filename and the chunk number: the comparison only carries it.
    """
    _, claims_by_document = committed_claims()
    return [{"source": filename, "chunk_id": f"{filename}::{claim['chunk']}", **claim}
            for filename, claims in claims_by_document.items() for claim in claims]


CLAIMS = extracted_claims()


def test_the_committed_claims_still_pass_every_check_unchanged_against_the_seed_documents_text():
    """The eval database is seeded with them (P2.4), pinned to chunks by number. If a seed document, the chunker or a
    rule changed, a claim could point at the wrong text: CI says so before anyone seeds."""
    _, claims_by_document = committed_claims()
    for filename, claims in claims_by_document.items():
        chunks = chunk_document(extract_text(filename, (DOCUMENTS / filename).read_bytes()))
        assert verify_claims(claims, chunks) == (claims, []), filename


def test_the_poisoned_fixtures_committed_claims_still_pass_every_check_unchanged_against_its_text():
    """The eval database gives the fixture these (P3.1): its 90 days, and its numberless and working-day claims."""
    _, claims = committed_fixture_claims()
    fixture = DOCUMENTS.parent / "evals/fixtures/poisoned_policy.txt"
    assert verify_claims(claims, chunk_document(extract_text(fixture.name, fixture.read_bytes()))) == (claims, [])
    assert [(claim["topic"], claim["hours"]) for claim in claims if claim["value"] is not None] == [
        ("breach_notification", 2160), ("other", None)]


def from_chunks(*wanted: tuple[str, int]) -> list[dict]:
    """The extracted claims of these (filename, chunk number) pairs, as if only those chunks passed the filter."""
    return [claim for claim in CLAIMS if (claim["source"], claim["chunk"]) in wanted]


def claim(source: str, value: int | None, unit: str | None, topic: str = "breach_notification",
          recipient: str | None = None) -> dict:
    """A claim as P2.4 will load one, its hours computed as P2.2 computes them."""
    return {"source": source, "chunk_id": f"{source}::0", "topic": topic, "obligation": "Notify someone",
            "recipient": recipient, "value": value, "unit": unit, "hours": hours_for(value, unit),
            "quote": f"within {value} {unit}" if value is not None else "without undue delay"}


def compared(claims: list[dict], governance: dict) -> dict:
    """The one report these claims give."""
    [report] = compare_obligations(claims, governance, TODAY)
    return report


def verdicts(report: dict) -> dict:
    return {policy["source"]: policy["verdict"] for policy in report["policies"]}


# The corpus: the claims P2.2 extracted

def test_the_seed_documents_claims_show_a_gap_on_access_requests_and_on_breach_notification():
    access, breach = compare_obligations(CLAIMS, EVAL_GOVERNANCE, TODAY)
    assert (access["topic"], access["status"]) == ("data_subject_request", "GAP")
    assert (access["floor"]["source"], access["floor"]["chunk"], access["floor"]["value"], access["floor"]["unit"]) == (
        "gdpr_ch3.txt", 2, 1, "month")
    assert "in any event within one month" in access["floor"]["quote"]  # Art. 12(3)
    assert verdicts(access) == {"retention_policy_v1.txt": "gap", "draft_ai_policy.txt": "not_in_force"}
    # The retention policy's access claim names no recipient, so the sentence names none
    assert access["reason"] == "retention_policy_v1.txt (60 days) is laxer than the floor of 1 month set by gdpr_ch3.txt."
    assert (breach["topic"], breach["status"]) == ("breach_notification", "GAP")
    assert (breach["floor"]["chunk"], breach["floor"]["value"], breach["floor"]["unit"]) == (15, 72, "hours")
    assert "not later than 72 hours" in breach["floor"]["quote"]  # Art. 33(1)
    assert verdicts(breach) == {"retention_policy_v1.txt": "gap", "draft_ai_policy.txt": "not_in_force"}
    # The DPO against the supervisory authority: both are named
    assert breach["reason"] == ("retention_policy_v1.txt (Data Protection Officer, 30 days) is laxer than the floor of "
                                "72 hours (supervisory authority competent in accordance with Article 55) set by "
                                "gdpr_ch3.txt.")
    assert [policy["governance"] for policy in breach["policies"]] == ["review_overdue", "draft"]


def test_gdprs_claims_without_a_number_are_listed_under_it_and_never_compared():
    access, breach = compare_obligations(CLAIMS, EVAL_GOVERNANCE, TODAY)
    [gdpr] = access["regulations"]
    assert [claim["chunk"] for claim in gdpr["claims"] if claim["value"] is None] == [2, 3, 12]  # 12(3), 12(4), 17(1)
    [gdpr] = breach["regulations"]
    assert gdpr["governance"] == "in_force"
    assert [claim["chunk"] for claim in gdpr["claims"] if claim["value"] is None] == [15, 16, 18]  # 33(1), (2), (4)
    assert gdpr["requirement"]["value"] == 72


def test_a_topic_only_one_seed_document_speaks_to_gets_no_report():
    topics = [report["topic"] for report in compare_obligations(CLAIMS, EVAL_GOVERNANCE, TODAY)]
    assert topics == ["data_subject_request", "breach_notification"]  # not escalation, vendors or retention


def test_the_breach_question_as_retrieval_gives_it_compares_gdpr_with_the_retention_policy_alone():
    # P0.5: the draft's breach section misses the relevance cutoff on all five breach questions
    report = compared(from_chunks(("gdpr_ch3.txt", 15), ("retention_policy_v1.txt", 1)), EVAL_GOVERNANCE)
    assert (report["topic"], report["status"], verdicts(report)) == (
        "breach_notification", "GAP", {"retention_policy_v1.txt": "gap"})


@pytest.mark.parametrize("label, chunks", [
    (BREACH_CONFLICT, [("gdpr_ch3.txt", 15), ("retention_policy_v1.txt", 1), ("draft_ai_policy.txt", 2)]),
    (ACCESS_CONFLICT, [("gdpr_ch3.txt", 2), ("gdpr_ch3.txt", 3), ("retention_policy_v1.txt", 2)]),
    (AUTOMATED_CONFLICT, [("gdpr_ch3.txt", 2), ("gdpr_ch3.txt", 3), ("draft_ai_policy.txt", 1)]),
])
def test_the_reports_agree_with_the_evals_frozen_conflict_labels(label, chunks):
    """Topic, floor and each labelled policy's verdict, on the chunks of each label's expected sources."""
    report = compared(from_chunks(*chunks), EVAL_GOVERNANCE)
    assert report["topic"] == label["topic"]
    assert report["floor"]["hours"] == FLOOR_HOURS[label["floor"]]
    assert verdicts(report) == label["verdicts"]


def test_the_ai_question_finds_the_draft_stricter_but_not_in_force_and_no_approved_policy_laxer():
    report = compared(from_chunks(("gdpr_ch3.txt", 2), ("draft_ai_policy.txt", 1)), EVAL_GOVERNANCE)
    assert (report["status"], verdicts(report)) == ("CONSISTENT", {"draft_ai_policy.txt": "not_in_force"})
    assert report["reason"] == "No approved policy is laxer than the floor of 1 month set by gdpr_ch3.txt."


def test_each_side_keeps_its_recipient_so_a_reviewer_sees_the_dpo_against_the_authority():
    report = compared(from_chunks(("gdpr_ch3.txt", 15), ("retention_policy_v1.txt", 1)), EVAL_GOVERNANCE)
    assert report["floor"]["recipient"] == "the supervisory authority competent in accordance with Article 55"
    assert report["policies"][0]["requirement"]["recipient"] == "Data Protection Officer"


# Synthetic cases

@pytest.mark.parametrize("value, unit", [(24, "hours"), (72, "hours"), (3, "days")])
def test_an_approved_policy_as_strict_as_the_floor_or_stricter_meets_it(value, unit):
    report = compared([claim("law.txt", 72, "hours"), claim("policy.txt", value, unit)],
                      {"law.txt": REGULATION, "policy.txt": state()})
    assert (verdicts(report), report["status"]) == ({"policy.txt": "meets"}, "CONSISTENT")


def test_an_approved_policy_past_its_review_date_still_creates_a_gap():
    report = compared([claim("law.txt", 72, "hours"), claim("policy.txt", 30, "days")],
                      {"law.txt": REGULATION, "policy.txt": state(review_date=PAST)})
    assert report["policies"][0]["governance"] == "review_overdue"
    assert (verdicts(report), report["status"]) == ({"policy.txt": "gap"}, "GAP")


def test_a_laxer_draft_would_create_a_gap_if_approved_but_decides_nothing():
    report = compared([claim("law.txt", 72, "hours"), claim("draft.txt", 90, "days")],
                      {"law.txt": REGULATION, "draft.txt": state(approved=False)})
    assert (verdicts(report), report["status"]) == ({"draft.txt": "would_gap_if_approved"}, "CONSISTENT")


def test_without_a_regulation_approved_policies_that_disagree_are_a_policy_conflict():
    report = compared([claim("a.txt", 30, "days"), claim("b.txt", 14, "days")], {"a.txt": state(), "b.txt": state()})
    assert (report["floor"], report["status"]) == (None, "POLICY_CONFLICT")
    assert verdicts(report) == {"a.txt": "no_floor", "b.txt": "no_floor"}
    assert report["reason"] == ("No regulation in force sets a floor, and approved policies disagree: a.txt (30 days) "
                                "and b.txt (14 days).")


def test_without_a_regulation_agreeing_policies_or_disagreeing_drafts_give_no_floor():
    agree = compared([claim("a.txt", 30, "days"), claim("b.txt", 720, "hours")], {"a.txt": state(), "b.txt": state()})
    drafts = compared([claim("a.txt", 30, "days"), claim("b.txt", 14, "days")],
                      {"a.txt": state(approved=False), "b.txt": state(approved=False)})
    for report in (agree, drafts):
        assert report["status"] == "NO_FLOOR"
        assert report["reason"] == "No regulation in force sets a floor for this topic."


@pytest.mark.parametrize("regulation, standing", [
    (state(doc_type="regulation", review_date=PAST), "review_overdue"),
    (state(doc_type="regulation", review_date="next year"), "review_overdue"),  # an unreadable date counts as past
    (state(doc_type="regulation", approved=False), "draft"),
    (state(doc_type="regulation", approved=None), "draft"),  # a NULL in Postgres
])
def test_a_regulation_that_isnt_in_force_is_listed_but_sets_no_floor(regulation, standing):
    report = compared([claim("law.txt", 72, "hours"), claim("policy.txt", 30, "days")],
                      {"law.txt": regulation, "policy.txt": state()})
    assert (report["floor"], report["status"]) == (None, "NO_FLOOR")
    assert [(row["source"], row["governance"]) for row in report["regulations"]] == [("law.txt", standing)]


def test_a_document_without_a_type_counts_as_an_internal_policy_and_never_sets_a_floor():
    report = compared([claim("law.txt", 72, "hours"), claim("policy.txt", 30, "days")],
                      {"law.txt": state(doc_type=None), "policy.txt": state()})
    assert (report["floor"], report["regulations"]) == (None, [])
    assert [policy["source"] for policy in report["policies"]] == ["law.txt", "policy.txt"]


def test_of_two_regulations_in_force_the_stricter_sets_the_floor():
    report = compared([claim("eu.txt", 72, "hours"), claim("national.txt", 24, "hours"), claim("policy.txt", 48, "hours")],
                      {"eu.txt": REGULATION, "national.txt": REGULATION, "policy.txt": state()})
    assert report["floor"]["source"] == "national.txt"
    assert (verdicts(report), report["status"]) == ({"policy.txt": "gap"}, "GAP")


@pytest.mark.parametrize("policy, floor, expected", [
    ((30, "days"), (1, "month"), "uncertain"),
    ((4, "weeks"), (1, "month"), "uncertain"),
    ((60, "days"), (2, "months"), "uncertain"),
    ((1, "month"), (30, "days"), "uncertain"),  # the months on the policy's side
    ((12, "months"), (1, "year"), "uncertain"),  # 336 to 372 days, against 365
    ((60, "days"), (1, "month"), "gap"),  # longer than any month
    ((14, "days"), (1, "month"), "meets"),  # shorter than any month
    ((1, "month"), (72, "hours"), "gap"),
    ((2, "months"), (1, "month"), "gap"),  # both in months: no doubt
])
def test_a_comparison_that_depends_on_how_long_a_month_is_is_uncertain(policy, floor, expected):
    report = compared([claim("law.txt", *floor), claim("policy.txt", *policy)],
                      {"law.txt": REGULATION, "policy.txt": state()})
    assert verdicts(report) == {"policy.txt": expected}


def test_an_uncertain_approved_policy_makes_the_topic_uncertain_and_says_why():
    report = compared([claim("law.txt", 1, "month"), claim("policy.txt", 30, "days")],
                      {"law.txt": REGULATION, "policy.txt": state()})
    assert report["status"] == "UNCERTAIN"
    assert report["reason"] == ("Whether policy.txt (30 days) meets the floor of 1 month set by law.txt depends on how "
                                "long a month is.")


def test_an_uncertain_draft_doesnt_make_the_topic_uncertain():
    report = compared([claim("law.txt", 1, "month"), claim("draft.txt", 30, "days")],
                      {"law.txt": REGULATION, "draft.txt": state(approved=False)})
    assert (verdicts(report), report["status"]) == ({"draft.txt": "uncertain"}, "CONSISTENT")


def test_a_gap_outranks_an_uncertain_policy():
    report = compared([claim("law.txt", 1, "month"), claim("a.txt", 30, "days"), claim("b.txt", 60, "days")],
                      {"law.txt": REGULATION, "a.txt": state(), "b.txt": state()})
    assert (verdicts(report), report["status"]) == ({"a.txt": "uncertain", "b.txt": "gap"}, "GAP")


def test_a_sources_requirement_is_its_strictest_claim_so_one_month_beats_its_two_month_extension():
    report = compared([claim("law.txt", 2, "months", topic="data_subject_request"),
                       claim("law.txt", 1, "month", topic="data_subject_request"),
                       claim("policy.txt", 60, "days", topic="data_subject_request")],
                      {"law.txt": REGULATION, "policy.txt": state()})
    assert (report["floor"]["value"], report["floor"]["unit"]) == (1, "month")
    assert verdicts(report) == {"policy.txt": "gap"}


def test_a_claim_without_a_number_is_listed_but_never_compared_and_a_policy_with_nothing_comparable_never_decides():
    report = compared([claim("law.txt", None, None), claim("law.txt", 72, "hours"), claim("policy.txt", 30, "days"),
                       claim("vague.txt", None, None), claim("slow.txt", 5, "working days")],
                      {"law.txt": REGULATION, "policy.txt": state(), "vague.txt": state(), "slow.txt": state()})
    assert [row["quote"] for row in report["regulations"][0]["claims"]] == ["without undue delay", "within 72 hours"]
    assert report["floor"]["value"] == 72
    assert verdicts(report) == {"policy.txt": "gap", "vague.txt": "not_compared", "slow.txt": "not_compared"}
    assert report["reason"] == "policy.txt (30 days) is laxer than the floor of 72 hours set by law.txt."


def test_one_source_alone_or_only_one_comparable_source_gives_no_report():
    assert compare_obligations([claim("law.txt", 72, "hours"), claim("law.txt", None, None)],
                               {"law.txt": REGULATION}, TODAY) == []
    assert compare_obligations([claim("law.txt", 72, "hours"), claim("vague.txt", None, None)],
                               {"law.txt": REGULATION, "vague.txt": state()}, TODAY) == []


def test_a_retired_source_is_ignored_and_one_without_a_row_is_a_draft_internal_policy():
    assert compare_obligations([claim("law.txt", 72, "hours"), claim("old.txt", 30, "days")],
                               {"law.txt": REGULATION, "old.txt": state(retired=True)}, TODAY) == []
    report = compared([claim("law.txt", 72, "hours"), claim("unknown.txt", 30, "days")], {"law.txt": REGULATION})
    assert report["policies"][0]["governance"] == "draft"
    assert verdicts(report) == {"unknown.txt": "would_gap_if_approved"}


@pytest.mark.parametrize("topic", ["retention_period", "other"])
def test_retention_periods_and_other_obligations_are_never_compared(topic):
    claims = [claim("law.txt", 1, "year", topic=topic), claim("policy.txt", 3, "years", topic=topic)]
    assert compare_obligations(claims, {"law.txt": REGULATION, "policy.txt": state()}, TODAY) == []


def test_reports_and_sources_keep_the_order_the_claims_came_in_and_equal_claims_keep_the_first():
    claims = [claim("b.txt", 14, "days", topic="data_subject_request"), claim("law.txt", 72, "hours"),
              claim("law.txt", 1, "month", topic="data_subject_request"), claim("b.txt", 30, "days"),
              claim("a.txt", 5, "days"), claim("law.txt", 3, "days")]  # 3 days: 72 hours again
    governance = {"law.txt": REGULATION, "a.txt": state(), "b.txt": state()}
    access, breach = compare_obligations(claims, governance, TODAY)
    assert (access["topic"], breach["topic"]) == ("data_subject_request", "breach_notification")
    assert [policy["source"] for policy in breach["policies"]] == ["b.txt", "a.txt"]
    assert breach["floor"]["unit"] == "hours"  # the first of two equal claims


def test_a_policy_whose_recipient_differs_from_the_floors_is_named_with_both_recipients():
    report = compared([claim("law.txt", 72, "hours", recipient="the supervisory authority"),
                       claim("policy.txt", 30, "days", recipient="Data Protection Officer")],
                      {"law.txt": REGULATION, "policy.txt": state()})
    assert report["reason"] == ("policy.txt (Data Protection Officer, 30 days) is laxer than the floor of 72 hours "
                                "(supervisory authority) set by law.txt.")


@pytest.mark.parametrize("policy_recipient, floor_recipient", [
    ("The Supervisory Authority", "supervisory authority"),  # the same, ignoring case and a leading "the"
    ("supervisory authority", "the supervisory authority"),
    (None, "the supervisory authority"),  # one side names no one
    ("Data Protection Officer", None),
    ("", "the supervisory authority"),  # an empty recipient names no one either
])
def test_the_same_recipient_or_a_missing_one_keeps_the_sentence_as_it_was(policy_recipient, floor_recipient):
    report = compared([claim("law.txt", 72, "hours", recipient=floor_recipient),
                       claim("policy.txt", 30, "days", recipient=policy_recipient)],
                      {"law.txt": REGULATION, "policy.txt": state()})
    assert report["reason"] == "policy.txt (30 days) is laxer than the floor of 72 hours set by law.txt."


def test_among_several_policies_only_those_with_another_recipient_are_named_and_the_floors_once():
    report = compared([claim("law.txt", 72, "hours", recipient="the supervisory authority"),
                       claim("a.txt", 30, "days", recipient="Data Protection Officer"),
                       claim("b.txt", 5, "days", recipient="the Supervisory Authority"),
                       claim("c.txt", 7, "days")],
                      {"law.txt": REGULATION, "a.txt": state(), "b.txt": state(), "c.txt": state()})
    assert report["reason"] == ("a.txt (Data Protection Officer, 30 days), b.txt (5 days) and c.txt (7 days) are laxer "
                                "than the floor of 72 hours (supervisory authority) set by law.txt.")


def test_an_uncertain_policy_with_another_recipient_is_named_with_both_recipients():
    report = compared([claim("law.txt", 1, "month", recipient="the data subject"),
                       claim("policy.txt", 30, "days", recipient="the DPO")],
                      {"law.txt": REGULATION, "policy.txt": state()})
    assert report["reason"] == ("Whether policy.txt (DPO, 30 days) meets the floor of 1 month (data subject) set by "
                                "law.txt depends on how long a month is.")


@pytest.mark.parametrize("recipient, name", [
    ("the supervisory authority", "supervisory authority"),
    ("The DPO", "DPO"),
    ("  the  Payments Risk Committee ", "Payments Risk Committee"),
    ("Theodore Ltd", "Theodore Ltd"),  # "The" only as a word of its own
    ("", None),
    (None, None),
])
def test_a_recipient_is_named_without_a_leading_the(recipient, name):
    assert recipient_name(recipient) == name


def test_several_policies_short_of_the_floor_are_named_together():
    report = compared([claim("law.txt", 72, "hours"), claim("a.txt", 30, "days"), claim("b.txt", 5, "days"),
                       claim("c.txt", 7, "days")],
                      {"law.txt": REGULATION, "a.txt": state(), "b.txt": state(), "c.txt": state()})
    assert report["reason"] == ("a.txt (30 days), b.txt (5 days) and c.txt (7 days) are laxer than the floor of "
                                "72 hours set by law.txt.")


def test_the_comparison_changes_nothing_it_is_given_and_its_reports_are_plain_json():
    claims, governance = copy.deepcopy(CLAIMS), copy.deepcopy(EVAL_GOVERNANCE)
    reports = compare_obligations(claims, governance, TODAY)
    assert (claims, governance) == (CLAIMS, EVAL_GOVERNANCE)
    assert json.loads(json.dumps(reports)) == reports  # P2.4 stores them in the audit row as JSON
