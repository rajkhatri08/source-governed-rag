"""Reviewer tokens: who may change a document's governance (P1.2).

REVIEWER_TOKENS holds name:token pairs, comma-separated: "raj:<token>,<name>:<token>". Each holder generates their own
token with `python -c "import secrets; print(secrets.token_urlsafe(32))"`, and is named after themselves, because the
name is what the governance history records as having made a change. Nothing here prints or logs a token.
"""
import secrets

MIN_TOKEN_LENGTH = 32  # token_urlsafe(32) gives 43 characters; a much shorter token could be guessed
MAX_NAME_LENGTH = 100  # what governance_events.actor holds


def reviewer_tokens(setting: str | None) -> dict[str, str]:
    """REVIEWER_TOKENS as {name: token}. Unset or blank gives {}: no reviewers, so every governance change is refused.

    Raises ValueError for an entry that isn't name:token, a name over MAX_NAME_LENGTH characters, a token shorter than
    MIN_TOKEN_LENGTH, or a name or token used twice. The message names the entry by its position and never quotes it:
    the entry holds a token.
    """
    reviewers: dict[str, str] = {}
    if setting is None or not setting.strip():
        return reviewers
    for position, entry in enumerate(setting.split(","), start=1):
        name, separator, token = entry.partition(":")
        name, token = name.strip(), token.strip()
        if not separator or not name or not token:
            raise ValueError(f"REVIEWER_TOKENS entry {position} isn't name:token")
        if len(name) > MAX_NAME_LENGTH:
            raise ValueError(f"REVIEWER_TOKENS entry {position}: the name is over {MAX_NAME_LENGTH} characters")
        if len(token) < MIN_TOKEN_LENGTH:
            raise ValueError(f"REVIEWER_TOKENS entry {position}: the token is under {MIN_TOKEN_LENGTH} characters")
        if name in reviewers:
            raise ValueError(f"REVIEWER_TOKENS entry {position} repeats an earlier entry's name")
        if token in reviewers.values():
            raise ValueError(f"REVIEWER_TOKENS entry {position} repeats an earlier entry's token")
        reviewers[name] = token
    return reviewers


def reviewer_for(token: str, reviewers: dict[str, str]) -> str | None:
    """The name of the reviewer whose token this is, or None.

    Every configured token is compared, with secrets.compare_digest and without stopping at a match: the time taken
    doesn't depend on how much of a token is right, so a token can't be guessed one character at a time from how
    long each wrong guess takes (a timing attack). Compared as bytes, because compare_digest refuses text that isn't
    ASCII, and a request's header can hold any character.
    """
    found = None
    for name, expected in reviewers.items():
        if secrets.compare_digest(token.encode(), expected.encode()):
            found = name
    return found
