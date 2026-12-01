"""The obligation extraction's scoring against hand labels (evals/extraction_scoring.py): pure, no model."""
from evals.extraction_scoring import matching_label, score_run

LABELS = [
    {"id": 1, "filename": "policy.txt", "chunk": 0, "topic": "breach_notification", "value": 30, "unit": "days",
     "hours": 720, "anchor": "notified within 30 days", "required": True},
    {"id": 2, "filename": "policy.txt", "chunk": 1, "topic": "incident_escalation", "value": 5, "unit": "working days",
     "hours": None, "anchor": "within 5 working days", "required": True},
    {"id": 3, "filename": "policy.txt", "chunk": 0, "topic": "breach_notification", "value": 30, "unit": "days",
     "hours": 720, "anchor": "not notified within 30 days", "required": False},
]


def claim(**fields) -> dict:
    """An accepted claim stating label 1, with any field replaced."""
    return {"chunk": 0, "quote": "The DPO must be NOTIFIED within  30 days of discovery", "topic": "breach_notification",
            "obligation": "Notify the DPO", "recipient": None, "value": 30, "unit": "Days", "hours": 720, **fields}


def document(accepted=(), rejected=(), failed=None, filename="policy.txt") -> dict:
    return {"filename": filename, "accepted": list(accepted), "rejected": list(rejected), "failed": failed}


def test_a_claim_states_a_label_by_its_chunk_anchor_value_and_unit_whatever_their_case():
    assert matching_label(claim(), "policy.txt", LABELS)["id"] == 1
    assert matching_label(claim(unit="day"), "policy.txt", LABELS)["id"] == 1
    for other in [claim(chunk=1), claim(value=72), claim(unit="hours"), claim(quote="The DPO must be told")]:
        assert matching_label(other, "policy.txt", LABELS) is None
    assert matching_label(claim(), "other.txt", LABELS) is None
    assert matching_label("not a claim", "policy.txt", LABELS) is None
    assert matching_label(claim(unit=None, value=None), "policy.txt", LABELS) is None


def test_precision_recall_topic_and_hours_over_one_run():
    escalation = claim(chunk=1, quote="A report must be filed within 5 working days", topic="other", value=5,
                       unit="working days", hours=None)
    invented = claim(quote="The DPO must be notified within 30 days", value=7, hours=168)  # matches no label
    scores = score_run([document([claim(), escalation, invented])], LABELS)
    assert scores["precision"] == {"right": 2, "of": 3}
    assert scores["recall"] == {"found": 2, "of": 2}
    assert scores["topic_accuracy"] == {"right": 1, "of": 2}  # the escalation was filed under "other"
    assert scores["hours_right"] == {"right": 2, "of": 2}
    assert scores["found"] == [1, 2]
    assert scores["unmatched_accepted"] == [{"filename": "policy.txt", **invented}]


def test_a_second_claim_for_the_same_label_is_a_duplicate_not_wrong_and_an_allowed_label_isnt_needed_for_recall():
    scores = score_run([document([claim(), claim(obligation="Tell the DPO")])], LABELS)
    assert (scores["precision"], scores["duplicates"]) == ({"right": 2, "of": 2}, 1)
    assert scores["recall"] == {"found": 1, "of": 2}  # label 3 isn't required, label 2 wasn't found


def test_the_verification_table_shows_what_the_rules_caught_and_what_they_cost():
    right_but_rejected = {"claim": claim(recipient="the authority"), "reason": "recipient not in the quote"}
    invented = {"claim": claim(quote="within 72 hours", value=72, unit="hours"), "reason": "quote not in its chunk"}
    malformed = {"claim": "a string", "reason": "malformed"}
    no_number = {"claim": claim(value=None, unit=None, quote="without undue delay"), "reason": "quote not in its chunk"}
    scores = score_run([document([claim()], [right_but_rejected, invented, malformed, no_number])], LABELS)
    assert scores["verification"] == {"accepted_and_right": 1, "accepted_but_unmatched": 0, "rejected_but_right": 1,
                                      "rejected_and_unmatched": 1}
    assert scores["wrongly_rejected"] == [{"filename": "policy.txt", "reason": "recipient not in the quote",
                                           "claim": right_but_rejected["claim"], "label": 1}]
    assert scores["rejections_by_reason"] == {"recipient not in the quote": 1, "quote not in its chunk": 2,
                                              "malformed": 1}


def test_claims_without_a_number_are_listed_not_scored():
    undue_delay = claim(value=None, unit=None, hours=None, quote="without undue delay")
    scores = score_run([document([undue_delay])], LABELS)
    assert scores["precision"] == {"right": 0, "of": 0}
    assert scores["without_number"] == [{"filename": "policy.txt", **undue_delay}]


def test_a_failed_document_finds_nothing_and_its_labels_stay_in_the_denominator():
    scores = score_run([document(failed="the model stopped before finishing (RECITATION)")], LABELS)
    assert scores["recall"] == {"found": 0, "of": 2}
    assert scores["failed_documents"] == [{"filename": "policy.txt",
                                           "reason": "the model stopped before finishing (RECITATION)"}]
