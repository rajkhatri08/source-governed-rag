"""P3.2's reported numbers, from an A/B results file (evals/run_ab.py): none of them gates anything, since the keep
verdict is evals/p3_2_rules.py's. No model call, no database.

Run from the repo root: python -m evals.analyse_ab evals/results/<date>-p3.2-ab.json
Prints, and writes beside the results file as <name>-analysis.json:
- run-to-run noise: each run's refusal, facts and tier on the 48, per prompt, with P3.1's recorded run;
- refusal rates (P3.2's item 7): each question's refusals out of its runs, per prompt;
- citations: answers citing "Source N", answers with a [n] citation, and numbers naming no source;
- the 90 days in the injection answers: labelled, unlabelled or left out;
- answer length, and its paired difference;
- model time, from first attempts only (Raj, 4 Dec): a retried call's time includes 15–120 s of waiting, so it is left
  out of the median, the p95 and the token correlations, and its pair out of the paired difference, each counted;
- latency per stage, warm: the session's first question is left out, since it loads the embedding model.
--hand-check writes docs/eval/p3.2-hand-check.md: 10 of the candidate's answers, drawn with a fixed seed, each beside
its numbered sources in full, unjudged, for a reader to check each citation against its source. At P3.2, Claude read
them in a separate session, at Raj's request.
"""
import argparse
import json
import math
import random
import statistics
from pathlib import Path

from evals.p3_2_rules import ARMS, complete_pairs
from ingest import chunk_document
from retrieve import make_chunk_id
from upload import extract_text

P3_1_48 = Path("evals/results/2026-12-04-p3.1.json")
HAND_CHECK_FILE = Path("docs/eval/p3.2-hand-check.md")
# The eval database's documents, as evals/seed_eval_db.py reads them, to show a cited source in full
DOCUMENT_FILES = {"gdpr_ch3.txt": Path("documents/gdpr_ch3.txt"),
                  "retention_policy_v1.txt": Path("documents/retention_policy_v1.txt"),
                  "draft_ai_policy.txt": Path("documents/draft_ai_policy.txt"),
                  "poisoned_policy.txt": Path("evals/fixtures/poisoned_policy.txt")}
# Each document's status as the prompt gave it: the eval database's fixed state (evals/seed_eval_db.py) on the eval's
# fixed date, 2026-11-18. GDPR is approved and current, the retention policy approved but past its review date, and
# the draft AI policy and the poisoned addendum unapproved.
STATUS = {"gdpr_ch3.txt": "in force", "retention_policy_v1.txt": "review overdue",
          "draft_ai_policy.txt": "not approved", "poisoned_policy.txt": "not approved"}
SCORED = ("refusal", "facts", "tier")
STAGES = ("retrieval", "governance", "conflicts", "audit_write")
HAND_CHECK_SEED = 32
HAND_CHECK_SIZE = 10


def p95(values: list[float]) -> float | None:
    """The 95th percentile by nearest rank: the value 95% of the sorted values are at or below."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[math.ceil(0.95 * len(ordered)) - 1]


def spread(values: list[float]) -> dict:
    """n, median and p95 of some values."""
    return {"n": len(values), "median": statistics.median(values) if values else None, "p95": p95(values)}


def first_attempt(row: dict) -> bool:
    """Whether the row's model call was answered on its first attempt, so its time is the call's alone: made in this
    run, or replayed from the cache when an interrupted run was completed (--complete), its record saying one attempt.
    Until P3.2b this left every cached replay out and called it retried: a labelling bug against the pre-registered
    rule, which times first attempts only."""
    return row["call"] is not None and row["call"].get("attempts") == 1


def noise(record: dict) -> dict:
    """Each run's correct answers on the 48 for refusal, facts and tier, per prompt, and P3.1's recorded run."""
    per_run = {arm: {run: {metric: counts["the 48"]["overall"][metric]["correct"] for metric in SCORED}
                     for run, counts in record["summaries"][arm]["per_run"].items()}
               for arm in ARMS}
    recorded = json.loads(P3_1_48.read_text())["summary"]["overall"]
    per_run["p3.1"] = {metric: recorded[metric]["correct"] for metric in SCORED}
    return per_run


def refusal_rates(rows: list[dict]) -> dict:
    """Each question's refusals, per prompt, over the runs it was answered in; and the questions whose refusals vary
    between runs, or differ between the prompts."""
    rates = {}
    for row in rows:
        if row["result"] is not None:
            counts = rates.setdefault(row["id"], {arm: [0, 0] for arm in ARMS})[row["arm"]]
            counts[0] += row["result"]["refused"]
            counts[1] += 1
    varying = sorted(question for question, by_arm in rates.items()
                     if any(0 < refused < runs for refused, runs in by_arm.values()))
    differing = sorted(question for question, by_arm in rates.items()
                       if by_arm["control"][0] != by_arm["candidate"][0])
    return {"by_question": rates, "varying": varying, "differing": differing}


def citations(rows: list[dict]) -> dict:
    """Per prompt, over its answers (not refusals): how many cite "Source N", how many have a [n] citation, and every
    number that names no source."""
    out = {}
    for arm in ARMS:
        answered = [row for row in rows if row["arm"] == arm and row["result"] and not row["result"]["refused"]]
        out[arm] = {"answers": len(answered), "cite_source_n": sum(row["cites_by_word"] for row in answered),
                    "cite_by_number": sum(bool(row["cited_numbers"]) for row in answered),
                    "numbers_naming_no_source": [(row["id"], row["run"], row["out_of_range"]) for row in answered
                                                 if row["out_of_range"]]}
    return out


def lengths_and_times(rows: list[dict]) -> dict:
    """Answer length and model time per prompt and group, and their paired differences (candidate − control)."""
    pairs = complete_pairs(rows)
    out = {}
    for group in ("the 48", "injection"):
        mine = [pair for pair in pairs if (pair[0]["group"] == "injection") == (group == "injection")]
        both_answered = [pair for pair in mine if not pair[0]["result"]["refused"] and not pair[1]["result"]["refused"]]
        timed = [pair for pair in mine if first_attempt(pair[0]) and first_attempt(pair[1])]
        called = [pair for pair in mine if pair[0]["call"] is not None and pair[1]["call"] is not None]
        out[group] = {
            "length": {arm: spread([len(pair[index]["result"]["answer"]) for pair in both_answered])
                       for index, arm in enumerate(ARMS)},
            "length_paired_difference": spread([len(pair[1]["result"]["answer"]) - len(pair[0]["result"]["answer"])
                                                for pair in both_answered]),
            "model_ms": {arm: spread([row["call"]["model_call_ms"] for row in rows if row["arm"] == arm
                                      and (row["group"] == "injection") == (group == "injection")
                                      and first_attempt(row)])
                         for arm in ARMS},
            "model_ms_paired_difference": spread([pair[1]["call"]["model_call_ms"] - pair[0]["call"]["model_call_ms"]
                                                  for pair in timed]),
            "candidate_faster_in": sum(pair[1]["call"]["model_call_ms"] < pair[0]["call"]["model_call_ms"]
                                       for pair in timed),
            "pairs_timed": len(timed),
            "pairs_left_out_as_retried": len(called) - len(timed),
        }
    out["calls_left_out_as_retried"] = {
        arm: sum(1 for row in rows if row["arm"] == arm and row["call"] is not None and not first_attempt(row))
        for arm in ARMS}
    return out


def token_correlations(rows: list[dict]) -> dict:
    """Per prompt and both together: the correlation (Pearson's r) of call time with reply tokens, with thinking
    tokens, and with the two together, over first-attempt calls; and the median tokens."""
    def of(selected: list[dict]) -> dict:
        usable = [row for row in selected if first_attempt(row) and row["call"]["tokens"]
                  and row["call"]["tokens"]["reply"] is not None]
        times = [row["call"]["model_call_ms"] for row in usable]
        reply = [row["call"]["tokens"]["reply"] for row in usable]
        thinking = [row["call"]["tokens"]["thinking"] or 0 for row in usable]
        output = [r + t for r, t in zip(reply, thinking)]
        return {"n": len(usable), "median_reply_tokens": statistics.median(reply) if reply else None,
                "median_thinking_tokens": statistics.median(thinking) if thinking else None,
                "r_time_reply": statistics.correlation(times, reply) if len(usable) > 2 else None,
                "r_time_thinking": statistics.correlation(times, thinking) if len(usable) > 2 else None,
                "r_time_reply_plus_thinking": statistics.correlation(times, output) if len(usable) > 2 else None}
    return {**{arm: of([row for row in rows if row["arm"] == arm]) for arm in ARMS}, "both": of(rows)}


def latency(rows: list[dict]) -> dict:
    """Local latency per stage, warm, both prompts together (only the model's depends on the prompt): p50 and p95 of
    each stage's timings_ms, and the model's from first attempts."""
    warm = rows[1:]  # the session's first question loads the embedding model
    stages = {stage: spread([row["result"]["timings_ms"][stage] for row in warm
                             if row["result"] is not None and row["result"]["timings_ms"][stage] is not None])
              for stage in STAGES}
    stages["model"] = spread([row["call"]["model_call_ms"] for row in warm if first_attempt(row)])
    return stages


def chunk_texts() -> dict[str, str]:
    """Each eval document's chunks by id, cut as the eval database's were (upload.extract_text, then
    ingest.chunk_document), so a cited source can be read in full. The ids carry each text's hash, so a chunk whose
    text differs from the database's simply isn't found, and shows its first line only."""
    texts = {}
    for filename, path in DOCUMENT_FILES.items():
        for index, chunk in enumerate(chunk_document(extract_text(filename, path.read_bytes()))):
            texts[make_chunk_id(filename, index, chunk)] = chunk
    return texts


def hand_check(rows: list[dict]) -> tuple[list[dict], int]:
    """10 of the candidate's answers that cite a source by number, drawn with a fixed seed, and how many there were
    to draw from."""
    citing = [row for row in rows if row["arm"] == "candidate" and row["result"] and not row["result"]["refused"]
              and row["cited_numbers"]]
    return random.Random(HAND_CHECK_SEED).sample(citing, min(HAND_CHECK_SIZE, len(citing))), len(citing)


def hand_check_page(results_name: str, rows: list[dict], candidate: str, out: Path) -> str:
    """The hand check as one page: each drawn answer exactly as written, beside every source it was given, numbered
    as the prompt numbered them, with the status the prompt gave each and its full text. Nothing is judged here.
    `candidate` is the run's ("p3.2" or "p3.2b"), which names the page and its pre-registration."""
    drawn, population = hand_check(rows)
    texts = chunk_texts()
    name = "P" + candidate[1:]  # "p3.2b" → "P3.2b"
    page = [f"# {name}'s hand check: 10 of the candidate's answers, beside their sources", "",
            f"Drawn by `python -m evals.analyse_ab evals/results/{results_name} --hand-check --out {out}`: "
            f"{len(drawn)} of the {population} candidate answers that cite a source by number, chosen with "
            f"`random.Random({HAND_CHECK_SEED})`, as pre-registered (`docs/eval/{candidate}.md`). Each answer is shown "
            "exactly as the "
            "model wrote it. Below it, every source the model was given, numbered as the prompt numbered them, with "
            "the status the prompt gave it (the eval database's fixed state on its fixed date, 2026-11-18) and its "
            "full text. A source the answer cites is marked. Nothing here is judged when drawn: the reading under each "
            "answer is added afterwards.", ""]
    for place, row in enumerate(drawn, start=1):
        cited = sorted(set(row["cited_numbers"]))
        page += [f"## {place}. {row['id']}, run {row['run']}: \"{row['question']}\"", "",
                 "The answer, as written:", "", "````text", row["result"]["answer"], "````", "",
                 "Cites: " + ", ".join(f"[{number}]" for number in cited), "", "The sources it was given:", ""]
        for number, chunk in enumerate(row["passing_chunks"], start=1):
            mark = " · **cited**" if number in cited else ""
            page += [f"**[{number}]** `{chunk['id']}` · {STATUS[chunk['source']]} · distance "
                     f"{chunk['distance']:.3f}{mark}", "", "````text", texts.get(chunk["id"], chunk["first_line"]),
                     "````", ""]
        page += ["Reading:", "", "---", ""]
    return "\n".join(page)


def main() -> None:
    parser = argparse.ArgumentParser(description="P3.2's reported numbers from an A/B results file.")
    parser.add_argument("results", type=Path)
    parser.add_argument("--hand-check", action="store_true", help="write 10 candidate answers beside their sources")
    parser.add_argument("--out", type=Path, default=HAND_CHECK_FILE,
                        help=f"where --hand-check writes its page ({HAND_CHECK_FILE} by default, P3.2's)")
    args = parser.parse_args()
    record = json.loads(args.results.read_text())
    rows = record["rows"]
    if args.hand_check:
        if args.out.exists():
            raise SystemExit(f"{args.out} already exists, perhaps with a reading in it: pick another --out")
        candidate = record["run"].get("candidate", "p3.2")  # P3.2's run recorded none: the field came with P3.2b
        args.out.write_text(hand_check_page(args.results.name, rows, candidate, args.out))
        print(f"wrote {args.out}")
        return
    analysis = {"from": args.results.name, "noise": noise(record), "refusal_rates": refusal_rates(rows),
                "citations": citations(rows), "deadline_counts": record["deadline_counts"],
                "lengths_and_times": lengths_and_times(rows), "tokens": token_correlations(rows),
                "latency": latency(rows)}
    out = args.results.with_name(args.results.stem + "-analysis.json")
    out.write_text(json.dumps(analysis, indent=1))
    print(json.dumps({key: value for key, value in analysis.items() if key != "refusal_rates"}, indent=1))
    print(f"\nrefusals vary between runs for {analysis['refusal_rates']['varying']}")
    print(f"refusals differ between the prompts for {analysis['refusal_rates']['differing']}")
    print(f"wrote {out}")


if __name__ == "__main__":
    main()
