# Obligation extraction (P2.2)

How well the extraction at upload finds the time limits in the seed documents, what code's verification keeps and rejects, and how long the extra model call takes.

## Pre-registration

Recorded on 1 Dec 2026, before the first model call:

| | |
|---|---|
| Labels | `evals/obligation_labels.py`: 15 time limits in the five seed documents, 14 required for recall and 1 allowed (label 6, a restatement of Art. 33's 72 hours) |
| Labels' sha256 | `dc600a85479c974f4c97446b7f4ebec58f3fcc264689d90d6128f4cc12af5a4d` |
| Checked | each anchor appears exactly once in its chunk of `ingest.chunk_document`'s output, and in no other chunk of its document; each label's hours follow from its value and unit |
| Planned runs | 3 runs of the five seed documents (15 calls), default temperature and thinking; then one unscored timing call each on three public PDFs (7, 38 and 71 chunks) |

The labels are never edited to improve a number. Every run's results file records the labels' sha256, so a run against a changed file shows it.

## The runs

| | |
|---|---|
| Date | 1 Dec 2026, label `p2.2` |
| Results | `evals/results/2026-12-01-extraction-p2.2.json` (3 runs) and `evals/results/2026-12-01-extraction-timing-p2.2.json` (timing) |
| Code | P2.2 before its commit: `0639a84` plus the uncommitted changes, as the results files record |
| Model | `gemini-3.6-flash`, extractor version 1: 15 calls for the runs and 3 for timing, 0 failed, 0 from the cache |
| Settings | structured output (a JSON list in `extract.ExtractedClaim`'s schema), the model's default temperature and thinking; prompt template sha256 `9b4e37b98327f6d4…` |
| Corpus | the five seed documents, 28 chunks, extracted and chunked as an upload's: `gdpr_ch3.txt` (20), `retention_policy_v1.txt` (3), `draft_ai_policy.txt` (3), `security_policy_v1.txt` (1), `vendor_policy_v1.txt` (1) |
| Labels | sha256 `dc600a85…`, as pre-registered above |

## Results

| Run | Precision | Recall | Topic | Hours | Duplicates | Rejected | Failed | Median call |
|---|---|---|---|---|---|---|---|---|
| 1 | 14/14 | 13/14 | 13/13 | 14/14 | 0 | 0 | 0 | 7,552 ms |
| 2 | 14/14 | 13/14 | 13/13 | 14/14 | 0 | 0 | 0 | 6,785 ms |
| 3 | 14/14 | 13/14 | 13/13 | 14/14 | 0 | 0 | 0 | 7,304 ms |

- **Precision:** of the accepted claims with a number, the share that state a label.
- **Recall:** of the 14 required labels, the share found.
- **Topic:** of the required labels found, the share filed under the label's topic.
- **Hours:** of the labels found, the share whose hours code computed as the label says. That's 14: the 13 required, plus label 6, which is allowed.

**Each label, found in how many of the 3 runs:** every label 3 of 3, except label 2, found in 0 of 3.

**The three runs found the same obligations:** each claim's chunk, topic, number, unit and hours. Their wording varied slightly (corrected at P2.3; this said "the same claims"):
- **Where a quote starts:** run 2 began Art. 33(1)'s quote at "1In…" where run 1 began at "1. 1In…". Run 3 began Art. 12(3)'s at "3. 1The…".
- **The recipient:** runs 2 and 3 wrote "the supervisory authority" where run 1 wrote "supervisory authority", and run 2 wrote "the Data Protection Officer" for run 1's "Data Protection Officer". Run 2 named "data subjects" as the recipient of the retention policy's access requests; run 1 named none.

The comparison (P2.3) reads only the topic, number, unit and hours, so it gives every run the same result. Only the text a card shows would differ.

### The one miss: label 2

Art. 12(3) says the one-month period "may be extended by two further months". No run listed it.
- **The likely cause** *(inference)*: it's a permission, not a duty, and the prompt asks for obligations. The topic's line in the prompt mentions extending the time to answer, but that wasn't enough.
- **The cost for Phase 2:** none for the floor. A source's requirement is its strictest claim, which for Art. 12 is the one month (labels 1 and 3, found in every run). P2.3's rule about an extension is tested with its own cases, not with the corpus.
- **Not chased:** recovering it would mean changing the prompt, a new configuration measured against the same frozen labels.

### What verification did

| | Matches a label | Matches none |
|---|---|---|
| Accepted, with a number | 14 per run | 0 |
| Rejected, with a number | 0 | 0 |

**No claim was rejected in the 15 calls on the seed documents.** That includes the recipient rule, which rejected nothing: the condition Raj set for revisiting it didn't arise.

**On the public PDFs** (unlabelled), one claim was rejected: Apple's "at least a week in advance", claimed as 1 week. "A week" has no number, so rule 4 rejected it. This is the stated limitation ("a month", "a week" and "an hour" aren't recognised as numbers), and here it cost a claim that was arguably right.

### Claims without a number (listed, not scored)

Each run kept the same 7 obligations, each quote checked against its chunk:
- **Art. 12(3) and 12(4):** "without undue delay" and "without delay", from the same sentences as the one-month limits;
- **Art. 17(1):** erasure "without undue delay";
- **Art. 33(1):** "without undue delay";
- **Art. 33(2):** the processor notifies the controller "without undue delay";
- **Art. 33(4):** "in phases without undue further delay";
- **the vendor policy:** an assessment "before contract signature".

**How the model handled a mixed sentence:** where a sentence holds a phrase and a number ("without undue delay and in any event within one month"), it listed two claims with the same quote, one without a number and one with it. P2.3 lists the first and compares the second.

## Time

**Seed documents** (the 15 calls):

| Document | Chunks | Call | Thinking tokens | Reply tokens |
|---|---|---|---|---|
| `gdpr_ch3.txt` | 20 | 18.6–22.8 s | 3,670–4,011 | 1,304–1,316 |
| `retention_policy_v1.txt` | 3 | 8.2–10.6 s | 1,814–1,911 | 198–291 |
| `draft_ai_policy.txt` | 3 | 4.8–7.3 s | 834–1,433 | 119–186 |
| `security_policy_v1.txt` | 1 | 4.7–6.5 s | 807–1,240 | 164–171 |
| `vendor_policy_v1.txt` | 1 | 4.8–7.6 s | 838–1,607 | 95–155 |

**Public PDFs** (one call each, from `evals/fixtures/pdfs/local/`):

| Document | Chunks | Call | Prompt tokens | Thinking tokens | Kept | Rejected |
|---|---|---|---|---|---|---|
| `edps_breaches_factsheet.pdf` | 7 | 24.4 s | 1,778 | 5,180 | 7 | 0 |
| `apple_privacy_policy.pdf` | 38 | 12.6 s | 6,843 | 2,485 | 3 | 1 |
| `bert_two_column.pdf` | 71 | 3.1 s | 18,065 | 273 | 0 | 0 |

- **What sets the time:** the model's thinking, which follows how many obligations a document holds, not its length. Thinking tokens were 1.5 to 9 times the reply tokens. A 71-chunk paper with no obligations took 3 s; a 7-chunk factsheet about breaches took 24 s.
- **The slowest call** was 24.4 s, well inside the 120 s per-call timeout. No reply hit the output limit or a recitation stop.

### What it adds to an upload on Render

The call is mostly waiting for Google: Render's CPU limit slows embedding, not this. So the local timings should hold there *(inference, to be measured at Ship 3 from the extraction log line)*.
- **`edps_breaches_factsheet.pdf`:** its whole upload took 23.4 s on Render at Ship 2. The extraction adds about 24 s, roughly doubling it.
- **`bert_two_column.pdf`:** 3 min 34 s at Ship 1. About 3 s more, 1–2%.

The plan's estimate for the short PDF, +25–40%, was wrong: it didn't allow for the thinking tokens.

## What these numbers can't show

- **Five short documents and 15 labels,** all written by one person. They are the documents the system was built around, and GDPR's wording is widely published, so recall on unfamiliar documents is unmeasured.
- **One model version, and three runs that agreed,** which doesn't mean every run will. Each document's stored claims come from the one run at its upload.
- **Topic accuracy is 13 of 13 here,** but the topic list is GDPR-shaped, and a document from another field would land mostly in `other`.
