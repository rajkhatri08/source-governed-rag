import pytest

from auth import MIN_TOKEN_LENGTH, reviewer_for, reviewer_tokens

# Fake tokens, the length token_urlsafe(32) gives: tests never see a real one
RAJ = "test-token-raj-0123456789abcdefghijklmnopq"
SECOND = "test-token-reviewer2-0123456789abcdefghijk"
REVIEWERS = {"raj": RAJ, "reviewer2": SECOND}


@pytest.mark.parametrize("setting", [None, "", "   "])
def test_no_reviewer_tokens_means_no_reviewers(setting):
    assert reviewer_tokens(setting) == {}


def test_reviewer_tokens_are_name_token_pairs_with_spaces_trimmed():
    assert reviewer_tokens(f" raj:{RAJ} , reviewer2 : {SECOND} ") == REVIEWERS


@pytest.mark.parametrize("setting", [
    "raj",  # no colon
    f":{RAJ}",  # no name
    "raj:",  # no token
    f"raj:{RAJ},",  # an empty entry after the last comma
    f"raj:{'x' * (MIN_TOKEN_LENGTH - 1)}",  # a token short enough to guess
    f"{'n' * 101}:{RAJ}",  # a name longer than governance_events.actor holds
    f"raj:{RAJ},raj:{SECOND}",  # one name twice
    f"raj:{RAJ},reviewer2:{RAJ}",  # one token twice: whose change would it be?
])
def test_a_malformed_setting_is_refused_without_repeating_any_token(setting):
    with pytest.raises(ValueError, match="REVIEWER_TOKENS entry") as raised:
        reviewer_tokens(setting)
    tokens = [entry.partition(":")[2].strip() for entry in setting.split(",")]
    assert not any(token and token in str(raised.value) for token in tokens)


def test_a_token_names_its_own_reviewer():
    assert reviewer_for(RAJ, REVIEWERS) == "raj"
    assert reviewer_for(SECOND, REVIEWERS) == "reviewer2"


@pytest.mark.parametrize("token", ["", "a-wrong-token", RAJ[:-1], RAJ + "x", RAJ.upper(), "tökén-ñot-ascii"])
def test_any_other_token_names_no_one(token):
    # The last one is text compare_digest refuses: compared as bytes, it's a wrong token, not a 500
    assert reviewer_for(token, REVIEWERS) is None


def test_with_no_reviewers_configured_no_token_is_accepted():
    assert reviewer_for(RAJ, {}) is None
