import pytest

from manual_grading import ExistingCell, GradeSnapshot, StudentRecord
from slack_notifications import (
    GradebookContact,
    build_gradebook_contacts,
    build_slack_draft,
    extract_gradebook_link,
)
from sync_grades import SyncError

LINK = "https://docs.google.com/spreadsheets/d/example/edit#gid=111"
CONTACT = GradebookContact("alice", "alice", "Alice Example", "U0ALICE", LINK, 2)


def snapshot(points=(0.8, 0.28), note="Visualization: 0.8/1.0 Add axis labels.", additional=""):
    return GradeSnapshot(
        (ExistingCell(1, points[0], note), ExistingCell(3, points[1], "")), additional
    )


def test_link_from_formula_or_plain_text():
    assert extract_gradebook_link(f'=HYPERLINK("{LINK}", "Gradebook")') == LINK
    assert extract_gradebook_link(f"see {LINK}") == LINK
    assert extract_gradebook_link("") == ""


def test_contacts_match_by_sheet_id_then_name():
    students = [
        StudentRecord("alice", "", "alice", "Alice Example"),
        StudentRecord("bob", "", "bob", "Bob Sample"),
        StudentRecord("carol", "", "carol", "Carol Test"),
    ]
    rows = [
        ["Name", "Gradebook", "Slack ID"],
        ["A. Example", LINK, "u0alice"],
        ["Bob Sample", "", "U0BOB"],
    ]
    contacts = build_gradebook_contacts(students, rows, {"111": "alice"})
    by_name = {c.username: c for c in contacts}

    assert by_name["alice"].slack_id == "U0ALICE"
    assert by_name["alice"].gradebook_link == LINK
    assert by_name["bob"].slack_id == "U0BOB"
    assert by_name["carol"].slack_id == ""


def test_message_includes_comments_feedback_and_link(lab2_spec):
    draft = build_slack_draft(
        CONTACT, lab2_spec, snapshot(additional="Nice work."), contact_name="Prof. Example"
    )
    assert draft.message.startswith("Hello Alice Example! Here is your feedback")
    assert "\tVisualization: 0.8/1.0 Add axis labels." in draft.message
    assert "> Nice work." in draft.message
    assert LINK in draft.message
    assert "reach out to Prof. Example on Slack" in draft.message


def test_missing_submission_gets_a_different_opening(lab2_spec):
    draft = build_slack_draft(
        CONTACT, lab2_spec, snapshot(points=(None, None), note="", additional="Missing: No file.")
    )
    assert "There is an issue to resolve" in draft.message


def test_ungraded_assignment_is_not_sent(lab2_spec):
    with pytest.raises(SyncError, match="score has not been entered"):
        build_slack_draft(CONTACT, lab2_spec, snapshot(points=(None, 0.28)))


def test_contact_needs_a_valid_slack_id(lab2_spec):
    bad = GradebookContact("alice", "alice", "Alice", "not-an-id", LINK, 2)
    with pytest.raises(SyncError, match="Slack ID"):
        build_slack_draft(bad, lab2_spec, snapshot())
