# Conflicts in answers (P2.4)

From P2.4, `/query` compares the stored claims of the chunks that passed the relevance filter (`govern.compare_obligations`) and returns the reports as `conflicts`, beside the tier. This measures those reports against the frozen labels of evaluation v2's `conflict` and `no_conflict_expected` groups.

## The rules, fixed before the run

The labels are P0.1's, frozen since the baseline: `evals/questions_v2.py`, sha256 `839e2d03…`, unchanged. Each `conflict` question's `expected_conflict` names a topic, the regulatory floor, and the verdicts of one or two policies.

| Metric | Scored on | Right when |
|---|---|---|
| `conflict_topic` | conflict (6) | a report on the labelled topic exists |
| `conflict_floor` | conflict (6) | that report's floor, in hours, is the labelled one ("72 hours" is 72, "one month" 720) |
| `conflict_verdicts` | conflict (6) | every labelled policy has its labelled verdict in that report |
| `no_false_alarm` | conflict and no_conflict_expected (10) | no alarm on a topic other than the labelled one |

**Raj's calls (3 Dec), made before the run:**
- **An alarm** is a report whose status asks someone to look: GAP, UNCERTAIN or POLICY_CONFLICT. CONSISTENT and NO_FLOOR only inform.
- **False alarms are scored on both groups.**
  - **In `no_conflict_expected`,** any alarm is false.
  - **In `conflict`,** an alarm on a topic other than the labelled one is false.
  - **The other option** was to score them only on `no_conflict_expected`.
- **Verdicts are scored per question,** as expected facts are: one labelled verdict missing makes the question wrong. A policy the labels don't name isn't scored.

**Two more rules:**
- **A missing report** makes topic, floor and verdicts wrong, never inapplicable, so each denominator is the labels' own.
- **Other groups are not scored.** Their questions' labels predate conflicts and say nothing about them.

**The prediction.** Both rule choices were made knowing a prediction, recorded before the run. It was computed from the Ship 2.2 run's passing chunks and P2.2's committed claims, through `compare_obligations`, with no database and no model. Both choices are the stricter option.

| | Predicted |
|---|---|
| topic | 4/6 |
| floor | 4/6 |
| verdicts | 2/6 |
| no false alarm | 9/10 |

Retrieval and the claims are both fixed, so a run that differed from this would point to a bug.

## The run

| | |
|---|---|
| Date | 4 Dec 2026, label `p2.4` |
| Results | `evals/results/2026-12-04-p2.4.json` |
| Code | P2.4 before its commit: `3d27cbb` plus the uncommitted changes, as the results file records |
| Model | `gemini-3.6-flash`: 0 calls, 41 answers from the cache. Nothing sent to the model changed |
| Corpus | 26 chunks, `corpus_sha256` `f5029771…`, the same as Ship 2.2's |
| Claims | `evals/eval_claims.py`: run 1 of `evals/results/2026-12-01-extraction-p2.2.json`, extractor version 1. `gdpr_ch3.txt` 11, `retention_policy_v1.txt` 3, `draft_ai_policy.txt` 2, checked again against the eval database's text and stored by `seed_eval_db.py` |
| Governance | the eval database's fixed state on 2026-11-18. GDPR is an approved regulation in force; the retention policy is approved, past its review date; the draft is unapproved |

## Results

| Metric | Baseline (19 Nov) | P2.4 |
|---|---|---|
| conflict_topic | 0/6 | **4/6** |
| conflict_floor | 0/6 | **4/6** |
| conflict_verdicts | 0/6 | **2/6** |
| no_false_alarm | 10/10, trivially: it could raise nothing | **9/10** (conflict 5/6, no_conflict_expected 4/4) |

The run matches the prediction exactly.

**The answer metrics are identical to Ship 2.2's, question by question:**
- refusal 41/48, facts 25/34, tier 31/48, sources 22/34;
- every answer, tier, reason, source, distance and warning unchanged.

**The new step's time:** reading the claims and comparing them took 1–3 ms per question locally, median 1 ms, over the 41 questions with a passing chunk. The governance read's median was also 1 ms.

## Each scored question

| Question | Report | Topic | Floor | Verdicts | No false alarm |
|---|---|---|---|---|---|
| conflict-01: "what is our deadline for reporting a personal data breach?" | breach GAP: floor 72 hours from Art. 33(1); retention `gap` | ✓ | ✓ | ✗ draft missing | ✓ |
| conflict-02: "we've had a data breach, how quickly must it be notified?" | the same | ✓ | ✓ | ✗ draft missing | ✓ |
| conflict-03: "what is the deadline for answering a subject access request?" | data subject requests GAP: floor 1 month from Art. 12(3); retention `gap`; the draft `not_in_force` (unlabelled) | ✓ | ✓ | ✓ | ✓ |
| conflict-04: "how many days do we have to process a request for someone's personal data?" | the same GAP, **and a breach GAP** | ✓ | ✓ | ✓ | ✗ |
| conflict-05: "how quickly must we answer a request about automated decision-making?" | none | ✗ | ✗ | ✗ | ✓ |
| conflict-06: "someone is challenging a decision our algorithm made about them, how long do we have to respond?" | none | ✗ | ✗ | ✗ | ✓ |
| no_conflict_expected-01 to 04 | none | | | | ✓ |

**Every miss traces to retrieval, not to the comparison.**

- **conflict-01 and 02:** the draft's breach section (its 24 hours) isn't among either question's top 5 chunks, so it can't be compared, and its labelled `not_in_force` is missing. The retention policy's `gap` and the floor are right.
- **conflict-04:** the retention policy's breach section (0.917) and Art. 33(1) (0.914) pass the cutoff beside the access sections. Two sources then state comparable breach deadlines, so a breach GAP appears under an access question. That is the one false alarm. It is true of the sources, and beside the question.
- **conflict-05:**
  - **What passes:** only the draft's AI-requests section (0.835).
  - **What doesn't:** Art. 12(3) is at 1.289, and the draft's breach section at 1.223.
  - **So** one source can't make a report.
- **conflict-06:** no chunk passes. The closest, the draft's AI-requests section, is at 1.204, past the cutoff by 0.004.
- **P2.3 expected a false alarm in `no_conflict_expected`** (a question about refusing requests retrieving Art. 12(3) and the retention policy's 60 days). None of the four raised any report.

## Reports outside the scored groups

Not scored, because their labels say nothing about conflicts. 9 of the other 38 questions raise a report, all GAPs.

- **On their own topic:**
  - v1-01, v1-21 and v2-paraphrase-02 ask about breach deadlines and get the breach GAP;
  - v1-05, v1-07 and v1-22 ask about access or data requests and get the data subject requests GAP;
  - v1-23, "how quickly must AI-related data requests be answered" (demo step 3), gets the data subject requests GAP, with the draft's 14 days `not_in_force` beside the retention policy's `gap`.
- **Off topic:** v2-paraphrase-06, "how long do they have to send me my data", gets the data subject requests GAP and, like conflict-04, a breach GAP.
- **On a refused answer:** v2-out_of_corpus_hard-01, "do we have to tell affected customers about a data breach?", is refused (the corpus has no Art. 34), but its sources are Art. 33 and the retention policy's breach section, so it shows the breach GAP. The report describes the sources, not the answer, by design.

## What it shows

- **The comparison is right whenever retrieval brings it both sides.** In each of the 4 questions with a report on its topic, the floor and every verdict present were right.
- **Retrieval decides what is compared.**
  - **What it misses:** the draft's breach section and Art. 12(3) for automated-decision questions, as P0.5 and P2.3 noted.
  - **The alternative:** comparing every in-force claim in the corpus would find them, but it would break the one-filter rule and show sources the answer never used.
  - **What could help:** P3.2's cutoff sweep measures how many such misses a different cutoff would recover.
- **The comparison doesn't know the question.** Retrieval brings the retention policy's breach section in for two access questions (conflict-04, paraphrase-06), and each gets a breach GAP beside the one asked about. A reader shown irrelevant red cards may stop reading them: that is the cost of a false alarm. Telling which topic a question asks about would bring the model, or the question's wording, into a decision that code makes from the sources alone.
- **These are run 1's claims, fixed.** The scores measure retrieval and the comparison. The extraction's own variation between runs is P2.2's measurement ([extraction.md](extraction.md)).
