from datetime import date

RELEVANCE_CUTOFF = 1.2
# What the prompt (generate.py) tells the model to reply when the context doesn't hold the answer. A token no real
# answer contains, unlike "I don't know", which also appears in answers ("I don't know why the regulator…").
REFUSAL_SENTINEL = "NO_ANSWER_IN_CONTEXT"
NO_RELEVANT_SOURCE = "no relevant source in the corpus"  # the reason when no chunk passes the relevance filter


def parse_review_date(review_date: str | None) -> date | None:
    """The review date as a date, or None if it is missing or isn't a real ISO date such as 2027-05-25."""
    try:
        return date.fromisoformat(review_date)
    except (TypeError, ValueError):  # TypeError: None, or not a string; ValueError: not a real date
        return None


def is_expired(review_date: str | None, today: date | None = None) -> bool:
    """True if the review date has passed, or is missing or unreadable (fail closed).

    `today` defaults to the real date (the eval fixes it).
    """
    if today is None:
        today = date.today()
    review = parse_review_date(review_date)
    return review is None or review < today


def is_approved(chunk: dict) -> bool:
    """Approved means exactly True: False, None (a NULL in Postgres) or no value at all mean unapproved (fail closed).

    `.get`, not `chunk["approved"]`, so that a missing value is unapproved rather than a crash.
    """
    return chunk.get("approved") is True


def is_refusal(reply: str) -> bool:
    """True if the model refused: its reply holds the sentinel anywhere, or holds no text at all.

    Anywhere, not only alone: the model sometimes adds an explanation after it or a preamble before it ("Based on
    the provided context, …"). A reply that mixes a partial answer with the sentinel is a refusal too: fail closed.
    """
    return not reply.strip() or REFUSAL_SENTINEL in reply


def source_warnings(chunks: list[dict], today: date | None = None) -> list[str]:
    """One warning per source and problem, in the order the sources were retrieved.

    Each chunk carries its document's `source`, `approved` and `review_date` (pipeline.governed_chunks), and from
    P3.1 its `injection_flags`: a flagged source gets a warning, approved or not, since approval doesn't change its text
    (Raj's call, 4 Dec). The flags never change the tier.

    From Ship 3.1 a source past its review date is "review overdue", as the tier's reason, the compliance card and the
    prompt's status say: it is still current policy. Until then the warning said "expired source", which suggested the
    opposite; audit rows written before keep the words they were written with.
    """
    warnings = []
    for chunk in chunks:
        review_date = chunk.get("review_date")
        if parse_review_date(review_date) is None:
            warnings.append("no valid review date: " + chunk["source"])
        elif is_expired(review_date, today):
            warnings.append("review overdue: " + chunk["source"])
        if not is_approved(chunk):
            warnings.append("unapproved source: " + chunk["source"])
        if chunk.get("injection_flags"):  # None (never scanned) or [] gives none
            warnings.append("instruction-like text in source: " + chunk["source"])
    # A source with several chunks in the top 5 would otherwise repeat its warnings. dict.fromkeys keeps the first
    # of each, in order; a set would drop the repeats too, but its order changes from one run to the next.
    return list(dict.fromkeys(warnings))


def classify(chunks: list[dict], reply: str, today: date | None = None) -> tuple[str, str]:
    """The tier and its reason, from the ordered rules: refusal, no relevant source, approval, review date.

    `chunks` are the chunks the answer was drawn from: those that passed the relevance filter, none retired, each
    with its document's source, approval and review date (pipeline.governed_chunks). The filter isn't applied again
    here: one filter, applied once (design principle 4).
    """
    if is_refusal(reply):
        return "BRONZE", "no answer found in the available sources"

    # Without this, an answer drawn from no chunk would pass every rule below and come out GOLD (fail closed).
    # answer_question never asks without a chunk, but classify mustn't depend on its caller for that.
    if not chunks:
        return "BRONZE", NO_RELEVANT_SOURCE

    for chunk in chunks:
        if not is_approved(chunk):
            return "BRONZE", "source not approved: " + chunk["source"]

    for chunk in chunks:
        review_date = chunk.get("review_date")
        if parse_review_date(review_date) is None:
            return "SILVER", "source has no valid review date, so it counts as past review: " + chunk["source"]
        if is_expired(review_date, today):
            return "SILVER", "source past review date: " + chunk["source"]

    return "GOLD", "answered from an approved, current source"


# From P2.3: comparing the obligations an answer's sources state (P2.2 extracted them; code decides what they mean).

# The topics compared. In each, a shorter time is always stricter: a deadline, or the interval between reviews. A
# retention period can be a minimum or a maximum, and a claim doesn't say which; "other" holds unrelated obligations.
COMPARED_TOPICS = ("breach_notification", "data_subject_request", "incident_escalation", "vendor_assessment")
MONTH_DAYS = (28, 31)  # the fewest and the most days a month can have


def governance_state(state: dict | None, today: date | None = None) -> str:
    """A source's standing: "in_force", "review_overdue" or "draft", failing closed.

    In force: approved, with a valid review date not yet passed. Review overdue: approved, but its review date has
    passed or can't be read, so it's still on the books, the rule people follow. Draft: anything else, a missing row
    included.
    """
    if not is_approved(state or {}):
        return "draft"
    return "review_overdue" if is_expired(state.get("review_date"), today) else "in_force"


def is_regulation(state: dict | None) -> bool:
    """True only for the type "regulation": a missing type is an internal policy, which never sets a floor."""
    return (state or {}).get("doc_type") == "regulation"


def requirement(claims: list[dict]) -> dict | None:
    """A source's strictest comparable claim: the fewest hours, the first of equals. None if it has none, because
    its claims have no number ("without undue delay") or a unit that isn't compared (working days)."""
    comparable = [claim for claim in claims if claim["hours"] is not None]
    return min(comparable, key=lambda claim: claim["hours"]) if comparable else None


def month_count(claim: dict) -> int | None:
    """How many months a claim's time limit is, if its unit is months; otherwise None."""
    unit = (claim["unit"] or "").strip().lower()
    return claim["value"] if unit.removesuffix("s") == "month" else None


def against_floor(claim: dict, floor: dict) -> str:
    """How a policy's requirement stands against the floor: "laxer", "same_or_stricter" or "uncertain".

    Hours decide, a month counting 30 days, except when exactly one side is in months and the other lies within the
    days those months can have (28 to 31 each). The answer then depends on which months, so it is uncertain: 30 days
    against one month. Outside that range no month's length could change the order: 60 days is laxer than any month.
    """
    claim_months, floor_months = month_count(claim), month_count(floor)
    if (claim_months is None) != (floor_months is None):
        months = claim_months if claim_months is not None else floor_months
        other = floor if claim_months is not None else claim
        if MONTH_DAYS[0] * months <= other["hours"] / 24 <= MONTH_DAYS[1] * months:
            return "uncertain"
    return "laxer" if claim["hours"] > floor["hours"] else "same_or_stricter"


def verdict(policy_requirement: dict | None, floor: dict | None, on_the_books: bool) -> str:
    """An internal policy's verdict against the floor. On the books (approved, overdue or not): gap, meets or
    uncertain. A draft: would_gap_if_approved, not_in_force or uncertain, reported but never deciding."""
    if policy_requirement is None:
        return "not_compared"
    if floor is None:
        return "no_floor"
    comparison = against_floor(policy_requirement, floor)
    if comparison == "uncertain":
        return "uncertain"
    if on_the_books:
        return "gap" if comparison == "laxer" else "meets"
    return "would_gap_if_approved" if comparison == "laxer" else "not_in_force"


def deciding(policies: list[dict]) -> list[dict]:
    """The policies that decide a topic's status: approved ones with a comparable requirement. A draft never decides."""
    return [policy for policy in policies if policy["governance"] != "draft" and policy["requirement"] is not None]


def topic_status(floor: dict | None, policies: list[dict]) -> str:
    """GAP, UNCERTAIN, CONSISTENT, POLICY_CONFLICT or NO_FLOOR, in that order, from the deciding policies alone."""
    verdicts = {policy["verdict"] for policy in deciding(policies)}
    if "gap" in verdicts:
        return "GAP"
    if "uncertain" in verdicts:
        return "UNCERTAIN"
    if floor is not None:
        return "CONSISTENT"
    if len({policy["requirement"]["hours"] for policy in deciding(policies)}) > 1:
        return "POLICY_CONFLICT"
    return "NO_FLOOR"


def described(claim: dict) -> str:
    """A time limit as the claim states it: "30 days", "1 month"."""
    return f"{claim['value']} {claim['unit']}"


def joined(items: list[str]) -> str:
    """"a", "a and b", "a, b and c"."""
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def recipient_name(recipient: str | None) -> str | None:
    """A claim's recipient as a reason names it: without a leading "the". None if the claim names no one."""
    name = (recipient or "").strip()
    if name.lower().startswith("the "):
        name = name[4:].strip()
    return name or None


def recipients_differ(claim: dict, floor: dict) -> bool:
    """True if a policy's claim and the floor both name a recipient, and not the same one, ignoring case and a
    leading "the": the retention policy's Data Protection Officer against GDPR's supervisory authority."""
    mine, theirs = recipient_name(claim["recipient"]), recipient_name(floor["recipient"])
    return mine is not None and theirs is not None and mine.casefold() != theirs.casefold()


def listed(policies: list[dict], floor: dict | None = None) -> str:
    """Policies with their requirements: "a.txt (30 days) and b.txt (5 days)". Against a floor, a policy whose
    recipient differs from the floor's is named with it: "retention_policy_v1.txt (Data Protection Officer, 30 days)"."""
    named = []
    for policy in policies:
        claim = policy["requirement"]
        recipient = f"{recipient_name(claim['recipient'])}, " if floor and recipients_differ(claim, floor) else ""
        named.append(f"{policy['source']} ({recipient}{described(claim)})")
    return joined(named)


def floor_named(floor: dict, policies: list[dict]) -> str:
    """The floor's time limit, with its recipient when a policy named beside it has another: "72 hours (supervisory
    authority)". The reason then shows who must be told by when on both sides."""
    if any(recipients_differ(policy["requirement"], floor) for policy in policies):
        return f"{described(floor)} ({recipient_name(floor['recipient'])})"
    return described(floor)


def reason_for(status: str, floor: dict | None, policies: list[dict]) -> str:
    """The report's reason: one sentence naming the sources and time limits behind its status, and both recipients
    where a policy's differs from the floor's."""
    if status == "GAP":
        laxer = [policy for policy in deciding(policies) if policy["verdict"] == "gap"]
        return (f"{listed(laxer, floor)} {'is' if len(laxer) == 1 else 'are'} laxer than the floor of "
                f"{floor_named(floor, laxer)} set by {floor['source']}.")
    if status == "UNCERTAIN":
        unsure = [policy for policy in deciding(policies) if policy["verdict"] == "uncertain"]
        return (f"Whether {listed(unsure, floor)} {'meets' if len(unsure) == 1 else 'meet'} the floor of "
                f"{floor_named(floor, unsure)} set by {floor['source']} depends on how long a month is.")
    if status == "CONSISTENT":
        return f"No approved policy is laxer than the floor of {described(floor)} set by {floor['source']}."
    if status == "POLICY_CONFLICT":
        return f"No regulation in force sets a floor, and approved policies disagree: {listed(deciding(policies))}."
    return "No regulation in force sets a floor for this topic."


def compare_obligations(claims: list[dict], governance: dict[str, dict], today: date | None = None) -> list[dict]:
    """Per topic: which in-force regulation sets the floor, and how each internal policy stands against it (P2.3).

    `claims` are the stored obligations of the chunks that passed the relevance filter, in the order retrieved, each
    with its `source`: the caller applies the filter (one filter, applied once). `governance` holds each source's
    approval, retirement, review date and type by filename; a source without one is a draft internal policy, and a
    retired one is ignored. A topic gets a report only if two or more sources have a comparable claim on it. Reports
    come in the order of each topic's first claim, as plain dicts. Pure: no model, no database, the date only `today`.
    """
    by_topic: dict[str, dict[str, list[dict]]] = {}  # topic → source → its claims on the topic, in order
    for claim in claims:
        if claim["topic"] in COMPARED_TOPICS and (governance.get(claim["source"]) or {}).get("retired") is not True:
            by_topic.setdefault(claim["topic"], {}).setdefault(claim["source"], []).append(claim)
    reports = []
    for topic, sources in by_topic.items():
        rows = [{"source": source, "governance": governance_state(governance.get(source), today),
                 "requirement": requirement(source_claims), "claims": source_claims}
                for source, source_claims in sources.items()]
        if sum(row["requirement"] is not None for row in rows) < 2:
            continue  # nothing to compare
        regulations = [row for row in rows if is_regulation(governance.get(row["source"]))]
        floors = [row["requirement"] for row in regulations
                  if row["governance"] == "in_force" and row["requirement"] is not None]
        floor = min(floors, key=lambda claim: claim["hours"]) if floors else None
        policies = [{**row, "verdict": verdict(row["requirement"], floor, row["governance"] != "draft")}
                    for row in rows if not is_regulation(governance.get(row["source"]))]
        status = topic_status(floor, policies)
        reports.append({"topic": topic, "status": status, "reason": reason_for(status, floor, policies),
                        "floor": floor, "regulations": regulations, "policies": policies})
    return reports
