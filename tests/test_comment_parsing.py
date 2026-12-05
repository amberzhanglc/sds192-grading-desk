import pytest

from conftest import make_comment
from sync_grades import SyncError, parse_grading_comments


def scores(updates):
    return {update.row: update.points for update in updates}


def notes(updates):
    return {update.row: update.note for update in updates}


def test_score_and_note_from_one_comment(lab2_spec):
    kind, updates, additional, warnings, _ = parse_grading_comments(
        [make_comment("Visualization: 0.8/1.0 Add axis labels.")], lab2_spec
    )
    assert kind == "standards"
    assert scores(updates) == {1: 0.8, 3: 0.28}
    assert notes(updates)[1] == "Visualization: 0.8/1.0 Add axis labels."
    assert notes(updates)[3] == ""
    assert "Add axis labels." in additional
    assert warnings == ()


def test_deduction_is_subtracted_from_full_credit(lab2_spec):
    _, updates, _, _, _ = parse_grading_comments(
        [make_comment("GitHub: -0.08 Commit more often.")], lab2_spec
    )
    assert scores(updates)[3] == pytest.approx(0.20)
    assert scores(updates)[1] == 1.0


def test_note_without_score_keeps_full_credit(lab2_spec):
    _, updates, _, _, _ = parse_grading_comments(
        [make_comment("Visualization: Consider a log scale.")], lab2_spec
    )
    assert scores(updates)[1] == 1.0
    assert notes(updates)[1] == "Visualization: Consider a log scale."


def test_latest_score_wins_and_all_notes_are_kept(lab2_spec):
    comments = [
        make_comment("Visualization: 0.5/1.0 Missing title.", 1, when="2026-10-01T12:00:00Z"),
        make_comment("Visualization: 0.7/1.0 Title added.", 2, when="2026-10-02T12:00:00Z"),
    ]
    _, updates, _, warnings, _ = parse_grading_comments(comments, lab2_spec)
    assert scores(updates)[1] == 0.7
    assert notes(updates)[1].splitlines() == [
        "Visualization: 0.5/1.0 Missing title.",
        "Visualization: 0.7/1.0 Title added.",
    ]
    assert any("more than one score" in warning for warning in warnings)


def test_comment_order_comes_from_timestamps(lab2_spec):
    comments = [
        make_comment("Visualization: 0.7/1.0 later", 1, when="2026-10-02T12:00:00Z"),
        make_comment("Visualization: 0.5/1.0 earlier", 2, when="2026-10-01T12:00:00Z"),
    ]
    _, updates, _, _, _ = parse_grading_comments(comments, lab2_spec)
    assert scores(updates)[1] == 0.7


def test_criterion_name_is_matched_loosely(lab2_spec):
    _, updates, _, warnings, _ = parse_grading_comments(
        [make_comment("visualization : 0.5/1.0")], lab2_spec
    )
    assert scores(updates)[1] == 0.5
    assert any("normalized" in warning for warning in warnings)


def test_several_criteria_in_one_comment(lab2_spec):
    body = "Visualization: 0.9/1.0 Nice plot.\nGitHub: 0.2/0.28 Few commits."
    _, updates, _, _, _ = parse_grading_comments([make_comment(body)], lab2_spec)
    assert scores(updates) == {1: 0.9, 3: 0.2}


def test_additional_line_goes_to_additional_feedback(lab2_spec):
    body = "Visualization: 0.9/1.0\nAdditional: Great work overall."
    _, _, additional, _, _ = parse_grading_comments([make_comment(body)], lab2_spec)
    assert additional.splitlines()[-1] == "Great work overall."


def test_complete_gives_full_credit(lab2_spec):
    kind, updates, additional, _, _ = parse_grading_comments(
        [make_comment("Complete: You have received full credit for this lab.")], lab2_spec
    )
    assert kind == "complete"
    assert scores(updates) == {1: 1.0, 3: 0.28}
    assert additional == "Complete: You have received full credit for this lab."


def test_later_complete_overrides_earlier_scores(lab2_spec):
    comments = [
        make_comment("Visualization: 0.5/1.0 Needs labels.", 1, when="2026-10-01T12:00:00Z"),
        make_comment("Complete: Fixed after resubmission.", 2, when="2026-10-03T12:00:00Z"),
    ]
    kind, updates, _, warnings, _ = parse_grading_comments(comments, lab2_spec)
    assert kind == "complete"
    assert scores(updates)[1] == 1.0
    assert notes(updates)[1] == "Visualization: 0.5/1.0 Needs labels."
    assert any("overrides" in warning for warning in warnings)


def test_earlier_complete_is_overridden_by_later_scores(lab2_spec):
    comments = [
        make_comment("Complete: looks fine", 1, when="2026-10-01T12:00:00Z"),
        make_comment("GitHub: 0.1/0.28 Only one commit.", 2, when="2026-10-02T12:00:00Z"),
    ]
    kind, updates, _, _, _ = parse_grading_comments(comments, lab2_spec)
    assert kind == "standards"
    assert scores(updates)[3] == 0.1


def test_missing_writes_feedback_but_no_scores(lab2_spec):
    kind, updates, additional, _, _ = parse_grading_comments(
        [make_comment("Missing: lab2.qmd was not found in the repository.")], lab2_spec
    )
    assert kind == "missing"
    assert updates == ()
    assert additional.startswith("Missing:")


def test_stated_total_must_match_the_gradebook(lab2_spec):
    with pytest.raises(SyncError, match="does not match"):
        parse_grading_comments([make_comment("Visualization: 0.8/2.0")], lab2_spec)


def test_score_above_maximum_is_rejected(lab2_spec):
    with pytest.raises(SyncError, match="outside"):
        parse_grading_comments([make_comment("Visualization: 1.5/1.0")], lab2_spec)


def test_unknown_criterion_is_rejected(lab2_spec):
    with pytest.raises(SyncError, match="unknown standard"):
        parse_grading_comments([make_comment("Mapping: 0.5/1.0")], lab2_spec)


def test_ignored_criteria_are_skipped(lab2_spec):
    comments = [make_comment("Interview: 2/3 Good answers.\nGitHub: 0.2/0.28")]
    _, updates, _, _, _ = parse_grading_comments(
        comments, lab2_spec, ignored_standard_names=["Interview"]
    )
    assert scores(updates)[3] == 0.2


def test_untagged_comments_alone_are_an_error(lab2_spec):
    with pytest.raises(SyncError, match="No criterion-tagged"):
        parse_grading_comments([make_comment("Nice job on this one!")], lab2_spec)
