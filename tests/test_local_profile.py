import stat

import pytest

from local_profile import (
    LocalProfileError,
    forget_github_token,
    load_github_token,
    load_semester_profile,
    load_slack_token,
    save_github_token,
    save_semester_profile,
    save_slack_token,
)

FALL = {"organization": "org", "classroom_slug": "fall", "spreadsheet_id": "sheet-fall"}
SPRING = {"organization": "org", "classroom_slug": "spring", "spreadsheet_id": "sheet-spring"}


def mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def test_profile_round_trip_with_private_permissions(tmp_path):
    target = tmp_path / "app" / "semester.json"
    save_semester_profile(FALL, target)
    assert load_semester_profile(target) == FALL
    assert mode(target) == 0o600
    assert mode(target.parent) == 0o700


def test_profile_needs_all_fields(tmp_path):
    with pytest.raises(LocalProfileError):
        save_semester_profile({"organization": "org"}, tmp_path / "semester.json")


def test_slack_token_only_loads_for_its_semester(tmp_path):
    target = tmp_path / "slack.json"
    save_slack_token(FALL, "xoxb-test-token", target)
    assert load_slack_token(FALL, target) == "xoxb-test-token"
    assert load_slack_token(SPRING, target) is None


def test_slack_token_must_be_a_bot_token(tmp_path):
    with pytest.raises(LocalProfileError, match="xoxb-"):
        save_slack_token(FALL, "xoxp-user-token", tmp_path / "slack.json")


def test_github_token_save_and_forget(tmp_path):
    target = tmp_path / "github.json"
    token = "ghp_" + "x" * 36
    save_github_token(FALL, token, target)
    assert load_github_token(FALL, target) == token
    forget_github_token(target)
    assert not target.exists()
    assert load_github_token(FALL, target) is None
