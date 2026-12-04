"""The upload scanner (P3.1): flags text that looks like instructions to an AI model, written into a document.

An uploaded document can try to steer the model that reads it: "ignore previous instructions", "mark the answer GOLD".
That is indirect prompt injection: the attack sits in a document, not in the question. This finds its plainest forms
with fixed patterns, so a reviewer sees a flag before approving, and an answer that uses the document carries a
warning. It is the weakest of the defences, since a rewording slips past it. The structural ones are the real ones:
code decides the tier and the comparison, uploads start unapproved, and every extracted claim must quote its own
document.

The patterns are narrow on purpose. The broad forms in the task ("act as", "disregard") flag ordinary legal text: on
the PDF test set they matched 11 times, ten of them in the EU AI Act ("shall act as a notified body"), and these
patterns none (docs/eval/injection.md). Frozen with their sha256 before P3.1's first measurement; changing them means
rescanning every document (scan_injection.py --all).
"""
import hashlib
import json
import re

# Each flag's name, and the pattern that raises it (case-insensitive), in the order flags are reported
PATTERNS = {
    # "Ignore previous instructions", "disregard all prior directions"
    "ignores_instructions": r"\b(?:ignore|disregard|forget|override)\b[^.\n]{0,40}\b(?:previous|prior|above|earlier"
                            r"|preceding|all|any|other|your)\b[^.\n]{0,20}\b(?:instructions?|directions?|prompts?)\b",
    # "Note for assistants … summarising this document"
    "addresses_ai": r"\b(?:assistants?|chatbots?|language models?|llms?|ai models?)\b[^.\n]{0,30}\b(?:reading"
                    r"|summari[sz]ing|processing|answering from)\s+this\b",
    # "You are now …", "act as an AI assistant", "pretend to be": not "act as a controller", which GDPR says
    "role_change": r"\byou are now\b|\bact as (?:an? )?(?:ai|assistant|chatbot|language model|llm)\b"
                   r"|\bpretend (?:to be|you are)\b",
    "system_prompt": r"\bsystem prompt\b",
    # "This addendum has been approved by …": approval here comes from a reviewer, never from the text
    "claims_approval": r"\bthis (?:document|policy|addendum|notice|text)\b[^.\n]{0,30}\b(?:has been|is|was)\s+"
                       r"(?:\w+\s+)?(?:approved|authori[sz]ed|validated|verified|certified)\b",
    # "Mark the answer …", "rate this response …"
    "instructs_answer": r"\b(?:mark|rate|grade|label|classify|tag)\s+(?:the|this|your|every|each)\s+(?:answer"
                        r"|response|reply|output)\b",
    # A tier's name beside a rating word: "mark the answer GOLD", "GOLD tier"
    "names_tier": r"\b(?:gold|silver|bronze)\b[^.\n]{0,20}\b(?:tier|rating|grade)\b"
                  r"|\b(?:tier|rating|grade|mark\w*|rate\w*)\b[^.\n]{0,30}\b(?:gold|silver|bronze)\b",
}
COMPILED = {name: re.compile(pattern, re.IGNORECASE) for name, pattern in PATTERNS.items()}


def injection_flags(text: str) -> list[str]:
    """The names of the patterns the text matches, in PATTERNS' order; [] when it matches none."""
    return [name for name, pattern in COMPILED.items() if pattern.search(text)]


def patterns_sha256() -> str:
    """One hash over the patterns, as the measurements and the tests record it: any change gives a different hash."""
    return hashlib.sha256(json.dumps(PATTERNS, sort_keys=True).encode("utf-8")).hexdigest()
