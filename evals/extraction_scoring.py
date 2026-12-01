"""Scoring of the obligation extraction (P2.2) against the hand labels in evals/obligation_labels.py: pure functions,
no database, no network.

- Precision: of the accepted claims with a number, the share that state a label.
- Recall: of the required labels, the share an accepted claim states.
- Topic accuracy: of the required labels found, the share whose claim has the label's topic, the one error the
  verification rules can't catch.
- Hours right: of the labels found, the share whose claim's hours equal the label's, which checks the conversion.
Claims without a number ("without undue delay") are listed, not scored: the labels hold only time limits with one.
"""
from collections import Counter

from extract import normalise


def unit_stem(unit: str) -> str:
    """A unit without case, spacing or a final "s": "Hours" and "hour" are the same unit."""
    return normalise(unit).removesuffix("s")


def matching_label(claim: object, filename: str, labels: list[dict]) -> dict | None:
    """The label a claim states, or None: the same document and chunk, the label's anchor in its quote (case and
    whitespace ignored), and the same value and unit. `claim` is what the model wrote, so it may be anything."""
    if not isinstance(claim, dict) or not isinstance(claim.get("quote"), str) or not isinstance(claim.get("unit"), str):
        return None
    for label in labels:
        if (label["filename"] == filename and claim.get("chunk") == label["chunk"]
                and normalise(label["anchor"]) in normalise(claim["quote"])
                and claim.get("value") == label["value"] and unit_stem(claim["unit"]) == unit_stem(label["unit"])):
            return label
    return None


def has_number(claim: object) -> bool:
    """True if the model gave the claim a number: what precision and the verification table count."""
    return isinstance(claim, dict) and claim.get("value") is not None


def score_run(documents: list[dict], labels: list[dict]) -> dict:
    """One run's numbers. `documents` holds each document's {"filename", "accepted", "rejected"}, as verify_claims gave
    them, and "failed" (a reason, or None). A failed document found nothing: its labels stay in the denominator."""
    found = {}  # label id → the first accepted claim that states it
    right = duplicates = 0
    numbered = []  # accepted claims with a number, each with its document
    unmatched = []  # accepted claims with a number that state no label
    wrongly_rejected = []  # rejected claims that state a label: what the rules cost
    rightly_rejected = []  # rejected claims with a number that state no label: what the rules caught
    for document in documents:
        filename = document["filename"]
        for claim in document["accepted"]:
            if claim["value"] is None:
                continue
            numbered.append(claim)
            label = matching_label(claim, filename, labels)
            if label is None:
                unmatched.append({"filename": filename, **claim})
                continue
            right += 1
            if label["id"] in found:
                duplicates += 1
            else:
                found[label["id"]] = claim
        for rejection in document["rejected"]:
            if not has_number(rejection["claim"]):
                continue
            label = matching_label(rejection["claim"], filename, labels)
            entry = {"filename": filename, "reason": rejection["reason"], "claim": rejection["claim"]}
            if label is None:
                rightly_rejected.append(entry)
            else:
                wrongly_rejected.append({**entry, "label": label["id"]})
    required = [label for label in labels if label["required"]]
    found_required = [label for label in required if label["id"] in found]
    return {
        "precision": {"right": right, "of": len(numbered)},
        "recall": {"found": len(found_required), "of": len(required)},
        "topic_accuracy": {"right": sum(found[label["id"]]["topic"] == label["topic"] for label in found_required),
                           "of": len(found_required)},
        "hours_right": {"right": sum(found[label["id"]]["hours"] == label["hours"] for label in labels
                                     if label["id"] in found),
                        "of": len(found)},
        "duplicates": duplicates,
        "found": sorted(found),
        "verification": {"accepted_and_right": right, "accepted_but_unmatched": len(unmatched),
                         "rejected_but_right": len(wrongly_rejected), "rejected_and_unmatched": len(rightly_rejected)},
        "rejections_by_reason": dict(Counter(rejection["reason"] for document in documents
                                             for rejection in document["rejected"])),
        "unmatched_accepted": unmatched,
        "wrongly_rejected": wrongly_rejected,
        "rightly_rejected": rightly_rejected,
        "without_number": [{"filename": document["filename"], **claim} for document in documents
                           for claim in document["accepted"] if claim["value"] is None],
        "failed_documents": [{"filename": document["filename"], "reason": document["failed"]}
                             for document in documents if document["failed"]],
    }
