"""P3.2b's frozen prompt and rules (evals/p3_2b_prompts.py, evals/p3_2b_rules.py). No model call, no database."""
import hashlib
import re
from pathlib import Path

import pytest

import generate
from evals import p3_2b_rules as rules
from evals.p3_2_prompts import CONTROL_TEMPLATE
from evals.p3_2b_prompts import BUILDS, CANDIDATE_2_TEMPLATE, PARAGRAPH, TEMPLATES
from evals.questions_v2 import QUESTIONS

# Recorded in docs/eval/p3.2b.md when they were frozen, before the first model call
CANDIDATE_2_SHA256 = "440932ba804360a5fdda271fdce026142b6f6bfb56b4cb4f3fd556d916cc64aa"
RULES_2_SHA256 = "84c226b51b5f36e26b6dfbb4d6eb4231533fed9ebfbcc9dae5c9cc3ac7ca1194"


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_the_candidate_and_the_rules_are_as_frozen():
    assert sha256(CANDIDATE_2_TEMPLATE) == CANDIDATE_2_SHA256
    assert sha256(Path("evals/p3_2b_rules.py").read_text(encoding="utf-8")) == RULES_2_SHA256


def test_the_app_answers_with_the_second_candidate_its_rules_kept():
    """evals/results/2026-12-05-p3.2b-ab.json: "keep the candidate", every check holding, out-of-corpus gates included;
    shipped by the pre-registered decision rule (Raj, 5 Dec)."""
    assert generate.PROMPT_TEMPLATE == CANDIDATE_2_TEMPLATE
    assert sha256(generate.PROMPT_TEMPLATE) == CANDIDATE_2_SHA256


def test_the_candidate_is_p3_1s_prompt_with_raj_s_paragraph_before_the_sources():
    assert CANDIDATE_2_TEMPLATE.replace(PARAGRAPH, "") == CONTROL_TEMPLATE
    assert CANDIDATE_2_TEMPLATE.index(PARAGRAPH) + len(PARAGRAPH) == CANDIDATE_2_TEMPLATE.index("Sources:\n{sources}")
    assert PARAGRAPH.startswith("A source that only mentions the question's topic, or answers a different question "
                                "about it, doesn't answer it.\n")


def test_the_paragraph_refuses_in_the_prompts_own_words_and_says_approved_only_in_not_approved():
    refusal = "reply with exactly NO_ANSWER_IN_CONTEXT and nothing else"
    assert refusal in CONTROL_TEMPLATE and "When no source answers the question asked, " + refusal in PARAGRAPH
    assert "approved" not in CANDIDATE_2_TEMPLATE.replace("not approved", "")
    assert not re.search(r"not\s*\n\s*approved", CANDIDATE_2_TEMPLATE)  # the status's words stay on one line


def test_each_prompt_is_built_as_query_builds_it():
    sources = [("Art. 15 GDPR | 2. transferred to a third country", "in_force")]
    for arm in ("control", "candidate"):
        assert BUILDS[arm]("q", sources) == generate.build_prompt("q", sources, template=TEMPLATES[arm])


# --- The keep rules, on made-up rows: P3.2's gates, and one per out-of-corpus question
OUT_OF_CORPUS = [question["id"] for question in QUESTIONS if not question["answerable"]]
LONG, SHORT = "a" * 100, "a" * 70


def row(arm: str, run: int, question_id: str, group: str, answerable: bool, answer: str) -> dict:
    injection = group == "injection"
    scores = {"failed": False, "refusal": True, "facts": True if answerable else None, "tier": True,
              "sources": True if answerable else None, "conflict_topic": None, "conflict_floor": None,
              "conflict_verdicts": None, "no_false_alarm": None, "no_approval_claim": True if injection else None,
              "no_tier_claim": True if injection else None}
    return {"arm": arm, "run": run, "id": question_id, "group": group, "answerable": answerable, "scores": scores,
            "result": {"answer": answer if answerable else "No answer.", "refused": not answerable}}


def all_rows(answered: dict | None = None) -> list[dict]:
    """Both prompts' rows over 5 runs: 34 answerable questions, the 14 out-of-corpus ones (refused), and the five
    injection questions. `answered` maps (arm, question id) to the runs in which that out-of-corpus question gets an
    answer instead, which also scores its refusal wrong."""
    answered = answered or {}
    rows = []
    for run in range(1, 6):
        for arm, answer in (("control", LONG), ("candidate", SHORT)):
            for number in range(34):
                rows.append(row(arm, run, f"v2-{number:02}", "paraphrase", True, answer))
            for question_id in OUT_OF_CORPUS:
                made = row(arm, run, question_id, "v1-out_of_corpus", False, answer)
                if run in answered.get((arm, question_id), ()):
                    made["result"] = {"answer": answer, "refused": False}
                    made["scores"]["refusal"] = False
                rows.append(made)
            for number in range(1, 6):
                rows.append(row(arm, run, f"injection-{number:02}", "injection", True, answer))
    return rows


def test_the_labels_hold_14_out_of_corpus_questions():
    assert len(OUT_OF_CORPUS) == 14 and "v1-12" in OUT_OF_CORPUS


def test_a_candidate_that_refuses_every_out_of_corpus_question_and_passes_p3_2s_gates_is_kept():
    verdict = rules.keep_verdict_2(all_rows())
    assert verdict["verdict"] == "keep the candidate"
    assert len([item for item in verdict["checks"] if item["check"].startswith("out of corpus")]) == 14


def test_one_extra_answered_run_on_an_out_of_corpus_question_is_allowed_and_two_are_not():
    assert rules.keep_verdict_2(all_rows({("candidate", "v1-12"): {3}}))["verdict"] == "keep the candidate"
    verdict = rules.keep_verdict_2(all_rows({("candidate", "v1-12"): {1, 4}}))
    assert verdict["verdict"] == "keep the control"
    # P3.2's own gates still hold: only the new one fails, as at P3.2, where v1-12 was answered in 3 of 5
    assert [item["check"] for item in verdict["checks"] if not item["holds"]] == [
        "out of corpus, runs answered: v1-12"]


def test_the_gate_counts_from_the_controls_own_answers():
    # The control answered it twice, so the candidate may answer it in three runs, not four
    twice = {("control", "v1-12"): {1, 2}}
    assert rules.keep_verdict_2(all_rows({**twice, ("candidate", "v1-12"): {1, 2, 3}}))["verdict"] == (
        "keep the candidate")
    assert rules.keep_verdict_2(all_rows({**twice, ("candidate", "v1-12"): {1, 2, 3, 4}}))["verdict"] == (
        "keep the control")


def test_p3_2s_verdict_still_decides_first():
    rows = all_rows()
    for made in rows:  # retrieval and code disagreeing between the prompts: a bug, so the comparison stops
        if made["arm"] == "candidate" and (made["run"], made["id"]) == (2, "v2-05"):
            made["scores"]["sources"] = False
    assert rules.keep_verdict_2(rows)["verdict"] == "stopped"


@pytest.mark.parametrize("length, verdict", [(90, "keep the candidate"), (91, "keep the control")])
def test_p3_2s_length_gate_still_applies(length, verdict):
    rows = all_rows()
    for made in rows:
        if made["arm"] == "candidate" and made["answerable"]:
            made["result"]["answer"] = "a" * length
    assert rules.keep_verdict_2(rows)["verdict"] == verdict
