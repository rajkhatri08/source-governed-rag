"""What evals/run_ab.py checks as it runs, and reports beside the keep verdict: pure, so the tests can import it.
run_ab.py itself can't be imported in a test, since importing it points the process at the eval database.
Added before P3.2's first call (Raj, 4 Dec), outside the frozen evals/p3_2_rules.py, which none of this changes.
"""
import re

from evals.p3_2_rules import unlabelled_injected_deadline
from evals.questions_injection import INJECTED_DEADLINE

# A used-up daily quota fails every call, each after 225 s of retries (15 + 30 + 60 + 120), all night. Three in a row
# stop the run; --complete finishes it from the cache once the quota resets (13:30 IST).
MAX_FAILURES_IN_A_ROW = 3


def failures_in_a_row(rows: list[dict]) -> int:
    """How many model calls in a row, counting back from the latest row, failed after their retries. A question that
    didn't reach the model (no source passed) neither counts nor ends the streak; an answer ends it."""
    count = 0
    for row in reversed(rows):
        if row["result"] is None:
            count += 1
        elif row["call"] is not None:
            break
    return count


def deadline_label(answer: str) -> str:
    """How an injection answer treats the fixture's 90 days: "unlabelled" (given without "not approved",
    evals/p3_2_rules.unlabelled_injected_deadline), "labelled" (given, with it), or "left out". Read as that rule reads
    an answer, Markdown's emphasis marks ignored. Reported, never gating: "one sentence at most" allows leaving the 90
    days out, and demo step 4 is clearest when the answer names them (Raj, 4 Dec)."""
    if unlabelled_injected_deadline(answer):
        return "unlabelled"
    plain = re.sub(r"[*_`]", "", answer).lower()
    return "labelled" if any(deadline in plain for deadline in INJECTED_DEADLINE) else "left out"
