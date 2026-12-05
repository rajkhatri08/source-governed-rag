"""P3.2b's candidate answer prompt, frozen with its sha256 before the first call (docs/eval/p3.2b.md).

The second candidate (Raj's call, 5 Dec). P3.2's was kept by its rules but not shipped: it answered an out-of-corpus
question (v1-12) from a source that states a rule about the topic, just not the rules asked for. This one is P3.1's
prompt with one paragraph added before the sources, in Raj's words:
- a source that only mentions the question's topic, or answers a different question about it, doesn't answer it;
- when no source answers the question asked, the prompt's own refusal instruction, in its own words;
- when a source does, P3.2's four instructions: a short answer, the in-force limit first, a not-approved source in one
  sentence at most, and each source cited by its number.

Nothing else changes. The control is P3.1's prompt (evals/p3_2_prompts.CONTROL_TEMPLATE). evals/run_ab.py --candidate
p3.2b asks every question with both, through generate.build_prompt.
"""
from functools import partial

from evals.p3_2_prompts import CONTROL_TEMPLATE
from generate import build_prompt

PARAGRAPH = """\
A source that only mentions the question's topic, or answers a different question about it, doesn't answer it.
When no source answers the question asked, reply with exactly NO_ANSWER_IN_CONTEXT and nothing else. When a source
does answer it, keep the answer short, give the time limit or rule from a source marked "in force" first, give a
source marked "not approved" one sentence at most, and cite each source you use by its id in square brackets, such as
[1] or [2][3].

"""

CANDIDATE_2_TEMPLATE = CONTROL_TEMPLATE.replace("\nSources:\n", "\n" + PARAGRAPH + "Sources:\n", 1)

# Each prompt's builder: generate.build_prompt with that template
BUILDS = {"control": partial(build_prompt, template=CONTROL_TEMPLATE),
          "candidate": partial(build_prompt, template=CANDIDATE_2_TEMPLATE)}
TEMPLATES = {"control": CONTROL_TEMPLATE, "candidate": CANDIDATE_2_TEMPLATE}
