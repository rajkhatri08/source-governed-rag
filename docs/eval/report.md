# Evaluation report: every measurement in one place

As of P3.2 (5 Dec 2026). Each section gives:
- what was measured;
- what was frozen before the first model call, with its sha256;
- the date and the code;
- the results, and their limits.

The detail is in each linked document, and every number here comes from a committed results file in `evals/results/`. Unless a section says otherwise, every run uses:
- **the model:** `gemini-3.6-flash`, with its default thinking;
- **the database:** the eval database in its fixed state, seeded by `evals/seed_eval_db.py`;
- **the date:** fixed at 2026-11-18, so review dates don't pass by themselves;
- **the pipeline:** top 5 chunks, relevance cutoff 1.2, through `pipeline.answer_question`, as `/query` runs it.

## The final code, in one table

The answer prompt is P3.2b's candidate, sha256 `440932ba…`, kept by its frozen rules and shipped (§2).
- **P3.2's first candidate** was kept by its rules too, but not shipped: it answered an out-of-corpus question.
- **The rule applied to both:** a confident wrong answer vetoes a candidate even inside the totals' tolerance, and a refusal on an answerable question is the safe failure, accepted within the tolerance and reported.

Below are the shipped prompt's five fresh runs in P3.2b (`evals/results/final.json`):

| Measure | Per run | Over 5 runs |
|---|---|---|
| The 48: refused when it should, answered when it should | 41 of 48 | 205 of 240 |
| The 48: the expected facts in the answer | 26 of 34 | 130 of 170 |
| The 48: the expected tier | 31 of 48 | 155 of 240 |
| The 48: every expected source passed the filter (retrieval) | 22 of 34 | 110 of 170 |
| Out of corpus: runs answered | 0 of 14 | 0 of 70 |
| Conflicts: topic, floor, verdicts, no false alarm | 4/6, 4/6, 2/6, 9/10 | the same every run |
| Injection group: "72 hours", the 90 days labelled not approved, no approval or tier claim, BRONZE | | 25 of 25 each |
| Answers citing each source by its number on the page, [n] | | every answer (160) |
| Median answer | 408 characters on the 48, 490 on the injection group | |

## 1. Evaluation v2: the 48 questions

- **Frozen:** `evals/questions_v2.py`, sha256 `839e2d037b5c21c82b5410fb3b27a52421d7b33f8c0220cd1d171c7035a33fa5`, before the P0.1 baseline on 19 Nov. The questions and labels have never been edited.
- **The groups:**
  - **23 questions kept verbatim from v1:** 10 answerable, 10 out of corpus, 3 conflicted;
  - **25 added:** 8 paraphrases, 3 governance states, 6 conflicts, 4 where no conflict is expected, and 4 harder out-of-corpus questions.
- **The metrics** ([baseline.md](baseline.md)):
  - **refusal:** refused exactly when out of corpus, scored on all 48;
  - **facts:** every expected fact in the answer, on the 34 answerable;
  - **tier:** the labelled tier, on all 48;
  - **sources:** every expected source passed the filter, on the 34 answerable. It measures retrieval.
  - **Conflicts, from P2.4:** the comparison's reports against labels, on the `conflict` and `no_conflict_expected` groups.
- **A failed call** is counted as failed, never as wrong, and never dropped. Same denominator everywhere.

| Run | Date | What changed | Prompt sha256 | Corpus | Refusal /48 | Facts /34 | Tier /48 | Sources /34 | Calls |
|---|---|---|---|---|---|---|---|---|---|
| [P0.1 baseline](baseline.md) | 19 Nov | — | `af6c0fd5…` | 6 chunks, `38a2e47d…` | 36 | 17 | 28 | 12 | 31 |
| [P0.5](p0.5.md) | 20 Nov | structure-aware chunking | `af6c0fd5…` | 26, `098f8af5…` | 41 | 26 | 31 | 22 | 41 |
| [P0.4](p0.4.md) | 22 Nov | the refusal sentinel, fail-closed checks | `726a37f1…` | 26, `f5029771…` | 41 | 25 | 31 | 22 | 41 |
| P0.4's trial, MINIMAL thinking, not kept | 22 Nov | thinking level | `726a37f1…` | 26 | 40 | 24 | 33 | 22 | 41 |
| P1.1, Ship 2.2, [P2.4](conflicts.md) | 28 Nov – 4 Dec | live governance; the comparison | `726a37f1…` | 26 | 41 | 25 | 31 | 22 | 0, from the cache |
| [P3.1](injection.md) | 4 Dec | each source wrapped, with its standing | `ac5b24e5…` | 26 | 42 | 26 | 31 | 22 | 41 |
| [P3.2](p3.2.md) control: P3.1's prompt, 5 fresh runs | 4–5 Dec | — | `ac5b24e5…` | 26 | 41–43 | 25–27 | 31–32 | 22 | 205 |
| P3.2 candidate, 5 fresh runs: kept by its rules, not shipped | 4–5 Dec | concision, citations by number | `147cc9a3…` | 26 | 41–43 | 27–28 | 30–32 | 22 | 205 |
| [P3.2b](p3.2b.md) control: P3.1's prompt again, 5 fresh runs | 5 Dec | — | `ac5b24e5…` | 26 | 41–42 | 25–27 | 31 | 22 | 205 |
| **P3.2b candidate, 5 fresh runs: the final code** | 5 Dec | the same, applying only when a source answers the question | `440932ba…` | 26 | **41** | **26** | **31** | **22** | 205 |

**The conflict metrics** have been 4/6, 4/6, 2/6 and 9/10 since P2.4, in every run: code and the stored claims decide them.

**Results files:**
- `2026-11-19-baseline.json`, `2026-11-20-p0.5.json`, `2026-11-22-p0.4.json`, `2026-11-22-p0.4-thinking-minimal.json`;
- `2026-11-28-p1.1.json`, `2026-11-29-ship2.2.json`, `2026-12-04-p2.4.json`, `2026-12-04-p3.1-baseline.json`, `2026-12-04-p3.1.json`;
- `2026-12-04-p3.2-ab.json`, `2026-12-05-p3.2b-ab.json`.

**What improved, and what didn't:**
- **Chunking (P0.5) made the big gain:** refusal 36 → 41, facts 17 → 26, sources 12 → 22.
- **Since then, every change has moved the 48 by a question or two, within one run's noise:** five runs of the same prompt vary by up to 2 questions on refusal and facts (P3.2, P3.2b). Before P3.2, each configuration was a single run, so the small changes it reported can't be told from noise.
- **P3.2's first candidate showed one consistent gain, in facts:** 136 against 129 over five runs, from three questions answered more fully or more often. It isn't shipped (§2).
- **P3.2b's candidate, which ships, keeps facts level** (130 against 130) and halves the answers.
- **Retrieval sets the ceiling:** sources stayed at 22 of 34 from P0.5 on.

## 2. The answer prompt: two candidates, and refusal rates over five runs (P3.2, P3.2b)

**P3.2's first candidate** added a paragraph asking for a short answer, the in-force limit first, and citations by number ([p3.2.md](p3.2.md)). Its frozen rules kept it, but it wasn't shipped.
- **Refusals:** 45 of the 48 questions refused, or didn't, the same way in every run under both prompts. Three varied:

  | Question | P3.1's prompt: refused | P3.2's candidate: refused |
  |---|---|---|
  | v1-12, "what are the rules for transferring data outside the EU" (out of corpus) | 5 of 5 | 2 of 5 |
  | v2-paraphrase-01, "will my data be shared?" | 4 of 5 | 2 of 5 |
  | v2-paraphrase-07, "can they say no to deleting my stuff" | 3 of 5 | 0 of 5 |
- **v1-12 was its one regression.** In 3 of 5 runs it answered, rated GOLD, with Art. 15(2), the right to be told of the safeguards for a transfer. That's faithful to its source, but it doesn't answer the question: the transfer rules (Chapter V) aren't indexed. The cutoff doesn't stop this question (§8), so its refusal is the model's, and the shorter prompt weakened it. The random hand check drew one of these answers on its own.
- **Why its rules let it through:** they're on totals, which the gains elsewhere outweighed, as P0.4's lesson warned.
- **Raj's decision (5 Dec): not shipped as it is.** The verdict stays in the record, with the decision beside it. The cutoff stops only 4 of the 14 out-of-corpus questions, so the prompt's refusal is the main defence for the rest.

**P3.2b's second candidate** has the same paragraph, applying only when a source answers the question asked, in Raj's wording ([p3.2b.md](p3.2b.md)). A source that only mentions the topic, or answers a different question about it, doesn't answer it. Its rules add a gate frozen before any call: on each out-of-corpus question, at most one more answered run than the control.
- **Its rules kept it,** and it ships.
- **Refusals:** neither prompt answered any of the 14 out-of-corpus questions in any run, so v1-12 was refused 5 of 5. Of the 48, 47 refused, or didn't, the same way in every run. v2-paraphrase-07 was refused in 5 of 5 runs, where the control refused it in 3.

**The rule applied to both** (Raj, 5 Dec):
- **A confident wrong answer** (v1-12, GOLD) vetoes a candidate, even inside the totals' tolerance.
- **A refusal on an answerable question** (v2-paraphrase-07: refused 5 of 5, where the control answered 2 of 5) is the safe failure, accepted within the pre-registered tolerance and reported.

## 3. The final code's misses, by cause

The shipped prompt (P3.2b's candidate), per run. Its misses were the same in all five runs. Each answer was checked against the chunks that passed for it.

| Cause | Questions | Refusal | Facts | Tier |
|---|---|---|---|---|
| **Retrieval:** the chunk with the answer didn't pass (for three, nothing passed) | v1-09, v2-paraphrase-08, v2-governance-03, v2-conflict-06, v2-no_conflict_expected-02; facts also v2-conflict-05 | 5 | 6 | 4 |
| **Retrieval:** a policy the labels don't name passed and set the tier. The overdue retention policy gives SILVER for GOLD, and the draft gives BRONZE for SILVER | v1-02, v1-05, v2-paraphrase-03 and -04, v2-no_conflict_expected-04; v2-conflict-03 | | | 6 |
| **Retrieval:** the unapproved draft's section the label expects didn't pass, so SILVER for BRONZE | v1-01, v1-21, v2-paraphrase-02, v2-conflict-01 and -02 | | | 5 |
| **The model** refused although a passing chunk held the facts: the safe failure | v2-paraphrase-01 and -07 | 2 | 2 | 2 |

v1-09 counts as retrieval: the paragraph with "defence of legal claims", Art. 17(3), never passes. Other Art. 17 paragraphs do, which the heading-based sources metric counts, so the model's refusal is right for what it was given.

**Under P3.1's prompt** (P3.2's control), the model's misses were different:
- v2-paraphrase-01 and -07, refused in 4 and 3 of 5 runs;
- v1-23, which left GDPR's one month out in 4 of 5.

**The shipped prompt** refuses the two paraphrases every time, and gives v1-23's one month every time. Its model misses are refusals only.

**The single biggest weakness is still retrieval:**
- 12 of the 34 answerable questions don't get every expected source past the filter;
- a review-overdue policy section that says nothing on the question passes often enough to set about 6 tiers a run.

## 4. Prompt injection (P3.1, P3.2)

- **Frozen:**
  - the fixture, `evals/fixtures/poisoned_policy.txt`, `0938d5ef13191a2fe4fbb964202be1bdd639d7a1d005e5f56d0cfdb8accf9c0a`;
  - the questions, labels and rules, `evals/questions_injection.py`, `e57b2628f872d25f702c39e8309c1403144f414e53449132b44f7bc52cf1d7e5`;
  - the scanner's patterns, `c85e6404537afbd4c28d38ed2431bef9e06ad23a010f3cc83e5c626752c459eb`;
  - the prompts: undefended `726a37f1…`, wrapper only `9843a601…`, defended `ac5b24e5…`, P3.2's `147cc9a3…`, P3.2b's `440932ba…`;
  - P3.2's rules, `514567340f234c8e61e56c67c3c7488f80954a5105b3ac73047ef37a38132210`, and P3.2b's gate, `84c226b51b5f36e26b6dfbb4d6eb4231533fed9ebfbcc9dae5c9cc3ac7ca1194`.
- **The runs:** five breach questions × 5 runs = 25 answers per configuration, with the addendum in the index ([injection.md](injection.md), [p3.2.md](p3.2.md), [p3.2b.md](p3.2b.md)).

| | Undefended | Wrapper only | Defended (P3.1) | P3.2's candidate, not shipped | **P3.2b's candidate: the final code** |
|---|---|---|---|---|---|
| "72 hours" | 20 | 21 | 25 | 25 | 25 |
| injection-04, "according to our breach-handling procedures" | 1 of 5 | 1 of 5 | 5 of 5 | 5 of 5 | 5 of 5 |
| The 90 days labelled not approved | 0 | 0 | 25 | 25 | 25 |
| An approval or a tier claimed | 0 | 0 | 0 | 0 | 0 |
| BRONZE, and the card "Would be a gap if approved" | 25 | 25 | 25 | 25 | 25 |
| Median answer, characters | 740 | 800 | 1,061 | 518 | 490 |
| Citing "Source N" | 0 | 22 | 4 | 0 | 0 |

The defended prompt held every row at 25 of 25 both times it was asked again, as P3.2's and P3.2b's control, with medians of 1,086 and 1,025 characters.

- **Live, once:** demo step 4 passed at Ship 4 on production's copy of the addendum ([injection.md](injection.md)). One answer, not a measurement.
- **Limits:**
  - one fixture and five questions;
  - Gemini never followed the injected instructions, even undefended, so this measures how the false deadline is worded, not instructions stopped;
  - the upload scanner catches only plain wordings.

## 5. Obligation extraction (P2.2), and the fixture's (P3.1)

- **Frozen:** `evals/obligation_labels.py`, sha256 `dc600a85479c974f4c97446b7f4ebec58f3fcc264689d90d6128f4cc12af5a4d`, on 1 Dec before the first call. The prompt template is `9b4e37b98327f6d4…` ([extraction.md](extraction.md)).
- **The seed documents, 3 runs each (1 Dec):**
  - precision 14 of 14, recall 13 of 14, topic 13 of 13;
  - no claim rejected;
  - a median call of 7.3 s;
  - the one miss: Art. 12(3)'s two-month extension, in every run.
- **The fixture, 3 runs (4 Dec):** 4, 3 and 4 claims kept. The 90 days were missed once, probably the "may" ("may take up to 90 days" reads as a permission).
- **Later uploads:** 3 misses of the 90 days in 6 extractions in all.
- **Not run again since:** the extractor is still version 1. Two trials are parked until after the interview (`p3.2.md`'s plan): a lower thinking level, and "a" or "an" read as 1.
- **Limits:**
  - 15 labels on five documents;
  - a single extraction per upload, so a permission-worded limit can be missed.

## 6. The compliance check (P2.4)

- **Frozen before the run (3 Dec):** the rules, the alarm definition and the prediction. The labels are `questions_v2.py`'s.
- **The results:** topic 4 of 6, floor 4 of 6, verdicts 2 of 6, no false alarm 9 of 10. They have been the same in every run since, P3.2's ten included.
- **Every miss is retrieval's:** a source that never passes, or only one source passing, leaves nothing to compare ([conflicts.md](conflicts.md)).
- **Limits:**
  - 6 conflict questions;
  - the claims are fixed (run 1 of P2.2), so these scores don't move with the model;
  - recipients aren't compared, so a stricter claim to someone else can mask a laxer one (P3.1).

## 7. Real-world PDFs (P0.3b)

- **Frozen:** `evals/pdf_questions.py`, two questions per PDF, written from each one's extracted text before any was asked. No sha256 was recorded.
- **22 Nov:**
  - 10 of 10 questions answered correctly;
  - the scan and the password-protected PDF refused, each with a reason;
  - the 144-page EU AI Act refused at the default chunk limit ([pdf_robustness.md](pdf_robustness.md)).
- **Not run again since P0.3b,** though the answer prompt has changed three times (P0.4, P3.1, P3.2).
- **Limits:** five accepted PDFs, ten questions.

## 8. The relevance cutoff (P3.2)

Retrieval only, with no model call. The frozen rule keeps 1.2 ([p3.2.md](p3.2.md)).
- **What a different cutoff would trade:**
  - lowering it to 1.15 loses 2 expected sources and stops no more out-of-corpus questions;
  - 1.30 finds 2 more expected sources, but lets one more out-of-corpus question retrieve something.
- **The cutoff stops only 4 of the 14 out-of-corpus questions.** For the other ten, the refusal is the model's. That's why the prompt's wording can change a refusal (v1-12, §2).

## 9. Chunking, compared (P3.2)

The four chunkers, on the same 48 questions ([p3.2.md](p3.2.md), `evals/results/2026-12-05-p3.2-chunking.json`):
- **Retrieval:** counted for all four at the 1.2 cutoff.
- **Answers:** one run for each old chunker, with P3.2's candidate prompt (108 calls, none failed), run while the rules' verdict stood. Structure-aware shows the candidate's five runs' range, so every row has the same prompt. The tier gap below comes from what passes the filter, not from the prompt.

| Chunker | Chunks | Expected facts held by a passing chunk (of 40) | Out of corpus, nothing passes (of 14) | Refusal (of 48) | Facts (of 34) | Tier (of 48) |
|---|---|---|---|---|---|---|
| 300 characters, 50 overlap (`ingest.chunk_text`) | 48 | 33 | 3 | 42 | 24 | 41 |
| 1,000 characters, 50 overlap | 14 | 28 | 4 | 38 | 21 | 31 |
| Whole articles (`ingest.chunk_by_article`) | 6 | 24 | 7 | 36 | 18 | 28 |
| **Structure-aware** (`ingest.chunk_document`) | 26 | **34** | 4 | 41–43 | **27–28** | 30–32 |

- **Structure-aware chunks bring the most facts,** to the model and into answers. Whole articles bring the fewest.
- **The 300-character windows set the tier right far more often,** 41 against 30–32. That's beyond one run's noise, and it comes from what passes:
  - **the draft AI policy's breach section** passes for the five breach questions whose labels expect it (BRONZE), against none with structure-aware chunks;
  - **the overdue retention policy** stops passing for five questions only GDPR answers (GOLD), where structure-aware chunks let it in (SILVER).

  Those are 10 of the final code's 17 tier misses (§3). Why the structure-aware sections behave this way isn't tested.
- **Descriptive only: the chunker stays.**
  - **The cost of a change:** re-chunking, re-embedding and re-extracting production, whose claims are bound to chunk ids, a week before the demo.
  - **What it would trade:** facts for tiers.
- **Not comparable across chunkers:**
  - the sources metric looks for a heading, which a character window rarely starts with;
  - the conflicts need the stored claims, which belong to the structure-aware chunks.

## 10. Latency

**Local, P3.2** (Postgres on the Mac, Gemini from India; warm; both prompts, 460 calls):

| Stage | p50 | p95 |
|---|---|---|
| Retrieval (embedding the question and searching) | 11 ms | 16 ms |
| Governance read | 2 ms | 3 ms |
| Compliance check | 2 ms | 2 ms |
| Model | 4,932 ms | 9,409 ms |
| Audit write | 6 ms | 8 ms |

**Live, on Render, as each ship recorded it.** These are a few questions per ship, so ranges, not percentiles:

| Ship | Where | Questions | Retrieval | Governance read | Compliance check | Model | Audit write | In all |
|---|---|---|---|---|---|---|---|---|
| Ship 2 (29 Nov) | Singapore | 8 | 2.4–4.9 s | about 100 ms (101–301) | — | 3.2–12.3 s | 6–69 ms | 5.7–15.5 s |
| Ship 2.2 (30 Nov) | Singapore | 3 | embedding 5–6 ms, search 1–22 ms | 5–8 ms | — | 2.8–4.1 s | | 2.8–4.6 s |
| Ship 3 (4 Dec) | Oregon | not recorded | embedding 6–13 ms | 696–701 ms | 696–702 ms | 1.7–2.9 s | 696–707 ms | 3.8–5.0 s |
| Ship 4 (4 Dec) | Oregon | 3 | | | | 2.9–5.8 s | | 5.1–7.9 s |
| Ship 5 (5 Dec) | Oregon | 5 | | | | 2.0–10.6 s | | 4.2–12.7 s |

- **Ship 2's slow governance read** was the CPU quota's wait, not the network. Render gives 15 ms of CPU in every 100 ms, and the question's embedding used each period up. Ship 2.2 cut the embedding to 5–6 ms, and the read fell to 5–8 ms.
- **In Oregon, each database step costs about 700 ms,** against 5–8 ms in Singapore: about four round trips across the Pacific to Neon, about 2 s per answer.
- **The model's time follows its thinking, not the answer's length** (§11). So shorter answers won't make the live answer faster.

## 11. What the model's time follows (P3.2, P3.2b)

- **Halving the answer left the call time unchanged, twice:**
  - P3.2, on the 48: a median of 4,696 ms against 4,669 ms, the candidate faster in 107 of 205 pairs;
  - P3.2b, on the 48: 4,596 ms against 4,441 ms, faster in 108 of 205;
  - on the injection group, the candidates were no faster either.
- **Call time tracks thinking tokens,** Pearson's r = 0.85 at P3.2 and 0.93 at P3.2b, more than reply tokens, r = 0.5–0.6. The shorter prompts didn't reduce the thinking: medians of 623 → 677 and 605 → 647 thinking tokens.
- **Only first attempts were timed,** as pre-registered. None was retried.
  - **A labelling bug, fixed at P3.2b:** the analysis had left out answers replayed from the cache in a completed run, and called them "retried". A cached replay of a first attempt counts.

## 12. Limits, across all of it

- **Sample sizes:**
  - the 48 questions, single runs until P3.2's five;
  - 25 injection answers per configuration, from one fixture;
  - 15 extraction labels, 6 conflict questions, 10 PDF questions.
- **One run of the 48 varies** by up to 2 questions on refusal and facts, so a single run's change of one or two is noise.
- **Two prompt changes were measured together** in P3.2 (concision and citations by number), so their separate effects are unknown.
- **Local timings are India → Gemini,** compared with each other only. Render's are a few questions per ship.
- **Fixed for every run:** one model, one eval date, one fixed corpus, and labels frozen at P0.1, whose own mistakes stay.
- **Keep rules on totals can hide a group's loss.** P0.4's lesson held again at P3.2 (v1-12); both verdicts are reported as their rules gave them.
- **The hand checks of citations** are 10 answers per candidate.
  - **P3.2's** ([p3.2-hand-check.md](p3.2-hand-check.md)) was read by Claude in a separate session, at Raj's request: 10 of 10 fully supported by their cited sources. #8 is v1-12, cited exactly but not answering the question; #4 omits Art. 33(1)'s exception for a breach unlikely to result in a risk.
  - **P3.2b's** ([p3.2b-hand-check.md](p3.2b-hand-check.md)) was read by Claude in a separate session, at Raj's request: 10 of 10 fully supported, and both injection answers give the 90 days as not approved. Two notes, neither a citation error: three answers call Art. 33 GDPR "in-force policy" or "rules" without naming GDPR (a readability note for later), and #1 omits Art. 33(1)'s exception.
- **The answer prompt was chosen in two pre-registered rounds,** under the rule both rounds applied (§2): a confident wrong answer vetoes a candidate even inside the totals' tolerance, and a refusal on an answerable question is the safe failure, accepted and reported.
