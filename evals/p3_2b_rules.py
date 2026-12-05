"""P3.2b's keep rules: P3.2's, unchanged, plus one gate per out-of-corpus question. Frozen with this file's sha256
before the first call (docs/eval/p3.2b.md, pinned by tests/test_p3_2b.py). Nothing here calls the model or reads a
database.

Raj's gate (5 Dec). P3.2's candidate answered an out-of-corpus question in 3 runs of 5 that P3.1's prompt refused every
time, and P3.2's rule, on totals, let it through. So: on each out-of-corpus question, the candidate may answer in at
most one more run than the control. Every P3.2 gate stays. evals/p3_2_rules.keep_verdict decides them, its own sha256
still pinned, and nothing here changes it.
"""
from evals.p3_2_rules import complete_pairs, keep_verdict

EXTRA_ANSWERS_ALLOWED = 1  # on each out-of-corpus question, over the runs


def answered_runs(pairs: list[tuple[dict, dict]], arm: int, question_id: str) -> int:
    """How many of its runs one prompt answered a question in (0: the control, 1: the candidate). A refusal, or no
    source passing the filter, isn't an answer."""
    return sum(1 for pair in pairs if pair[arm]["id"] == question_id and not pair[arm]["result"]["refused"])


def out_of_corpus_checks(rows: list[dict]) -> list[dict]:
    """One check per out-of-corpus question, a question its frozen labels call unanswerable: the candidate's answered
    runs at most the control's plus EXTRA_ANSWERS_ALLOWED. Over the pairs both prompts answered without a failed
    call."""
    pairs = complete_pairs(rows)
    questions = sorted({pair[0]["id"] for pair in pairs if pair[0]["answerable"] is False})
    checks = []
    for question_id in questions:
        control, candidate = answered_runs(pairs, 0, question_id), answered_runs(pairs, 1, question_id)
        checks.append({"check": f"out of corpus, runs answered: {question_id}", "control": control,
                       "candidate": candidate, "holds": candidate <= control + EXTRA_ANSWERS_ALLOWED,
                       "rule": f"candidate ≤ control + {EXTRA_ANSWERS_ALLOWED}", "kind": "keep"})
    return checks


def keep_verdict_2(rows: list[dict]) -> dict:
    """P3.2's verdict with the out-of-corpus checks added. "stopped" when P3.2's would be, since a check that retrieval
    and code decide differs; otherwise "keep the candidate" only if every check, P3.2's and the new ones, holds."""
    verdict = keep_verdict(rows)
    checks = verdict["checks"] + out_of_corpus_checks(rows)
    if verdict["verdict"] == "stopped":
        decided = "stopped"
    elif all(item["holds"] for item in checks):
        decided = "keep the candidate"
    else:
        decided = "keep the control"
    return {**verdict, "verdict": decided, "checks": checks}
