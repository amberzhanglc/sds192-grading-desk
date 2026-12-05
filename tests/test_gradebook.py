import pytest

from manual_grading import (
    ExistingCell,
    GoogleGradebookSession,
    GradeSnapshot,
    StudentRecord,
    build_manual_plan,
    build_miscellaneous_spec,
    build_quick_score_plan,
    extract_spreadsheet_id,
    list_assignment_names,
    list_miscellaneous_items,
    preview_rows,
    snapshots_equal,
)
from sync_grades import SyncError, build_assignment_spec

ALICE = StudentRecord("alice", "cls-lab-2-alice", "alice", "Alice Example")


def blank_snapshot(rows=(1, 3)):
    return GradeSnapshot(cells=tuple(ExistingCell(row, None, "") for row in rows), additional_feedback="")


def test_spec_is_read_from_reference_sheet(reference_rows):
    spec = build_assignment_spec(reference_rows, "Lab 2")
    assert [(s.name, s.points_possible, s.row) for s in spec.standards] == [
        ("Visualization", 1.0, 1),
        ("GitHub", 0.28, 3),
    ]
    assert spec.additional_feedback_row == 7


def test_criterion_heading_carries_down_to_later_rows(reference_rows):
    spec = build_assignment_spec(reference_rows, "Lab 3")
    assert [s.name for s in spec.standards] == ["Visualization"]


def test_spec_needs_a_feedback_row(reference_rows):
    reference_rows[7] = ["", "", "", ""]
    with pytest.raises(SyncError, match="Additional Assignment Comments"):
        build_assignment_spec(reference_rows, "Lab 3")


def test_spec_rejects_bad_point_values(reference_rows):
    reference_rows[0][4] = "one"
    with pytest.raises(SyncError, match="invalid Points Possible"):
        build_assignment_spec(reference_rows, "Lab 2")


def test_assignment_and_miscellaneous_lists(reference_rows):
    assert list_assignment_names(reference_rows) == ["Lab 2", "Lab 3"]
    assert list_miscellaneous_items(reference_rows) == ["Syllabus Quiz", "Peer Evaluation 1"]


def test_miscellaneous_spec_has_no_feedback_cell(reference_rows):
    spec = build_miscellaneous_spec(reference_rows, "Peer Evaluation 1")
    assert [(s.name, s.row) for s in spec.standards] == [("Miscellaneous", 5)]
    assert spec.additional_feedback_row == 0


@pytest.mark.parametrize(
    "value",
    [
        "https://docs.google.com/spreadsheets/d/abcdefghijklmnopqrstuvwxyz_123/edit#gid=0",
        "abcdefghijklmnopqrstuvwxyz_123",
    ],
)
def test_spreadsheet_id_from_url_or_bare_id(value):
    assert extract_spreadsheet_id(value) == "abcdefghijklmnopqrstuvwxyz_123"


def test_spreadsheet_id_rejects_junk():
    with pytest.raises(SyncError):
        extract_spreadsheet_id("not a sheet")


def test_manual_plan_checks_score_range(lab2_spec):
    with pytest.raises(SyncError, match="between 0 and 0.28"):
        build_manual_plan(lab2_spec, ALICE, {1: 1.0, 3: 0.5}, {}, "", blank_snapshot())


def test_manual_plan_needs_every_criterion(lab2_spec):
    with pytest.raises(SyncError, match="does not match"):
        build_manual_plan(lab2_spec, ALICE, {1: 1.0}, {}, "", blank_snapshot())


def test_manual_plan_needs_a_worksheet(lab2_spec):
    no_sheet = StudentRecord("bob", "cls-lab-2-bob", None)
    with pytest.raises(SyncError, match="no matching student worksheet"):
        build_manual_plan(lab2_spec, no_sheet, {1: 1.0, 3: 0.28}, {}, "", blank_snapshot())


def test_quick_score_plan(reference_rows):
    spec = build_miscellaneous_spec(reference_rows, "Syllabus Quiz")
    plan = build_quick_score_plan(spec, ALICE, 0, "Not submitted.", blank_snapshot((4,)))
    assert [(u.row, u.points, u.note) for u in plan.updates] == [(4, 0.0, "Not submitted.")]
    assert plan.additional_feedback_row == 0


def test_snapshot_comparison_ignores_formatting_differences():
    a = GradeSnapshot((ExistingCell(1, 0.28, "ok"), ExistingCell(3, None, "")), "Complete: done")
    b = GradeSnapshot((ExistingCell(1, "0.28", " ok "), ExistingCell(3, "", "")), "Complete: done ")
    assert snapshots_equal(a, b)


def test_snapshot_comparison_spots_a_changed_score():
    a = GradeSnapshot((ExistingCell(1, 0.28, ""),), "")
    b = GradeSnapshot((ExistingCell(1, 0.2, ""),), "")
    assert not snapshots_equal(a, b)


def test_preview_lists_each_cell(lab2_spec):
    plan = build_manual_plan(
        lab2_spec, ALICE, {1: 0.8, 3: 0.28}, {1: "Add labels."}, "Add labels.", blank_snapshot()
    )
    rows = preview_rows([plan], lab2_spec)
    assert [(r["Standard"], r["Cells"], r["New score"]) for r in rows] == [
        ("Visualization", "F1:G1", 0.8),
        ("GitHub", "F3:G3", 0.28),
        ("Additional Feedback", "G7", None),
    ]


class FakeBook:
    def __init__(self):
        self.writes = []

    def values_batch_update(self, body):
        self.writes.append(body)


def session_with(live_snapshots):
    session = object.__new__(GoogleGradebookSession)
    session.book = FakeBook()
    session.read_snapshots = lambda titles, spec: {title: live_snapshots[title] for title in titles}
    return session


def test_write_sends_one_batch(lab2_spec):
    plan = build_manual_plan(lab2_spec, ALICE, {1: 0.8, 3: 0.28}, {1: "Add labels."}, "Add labels.", blank_snapshot())
    session = session_with({"alice": blank_snapshot()})
    session.apply_plans([plan])
    [body] = session.book.writes
    assert body["data"] == [
        {"range": "'alice'!F1:G1", "values": [[0.8, "Add labels."]]},
        {"range": "'alice'!F3:G3", "values": [[0.28, ""]]},
        {"range": "'alice'!G7", "values": [["Add labels."]]},
    ]


def test_write_stops_if_sheet_changed_after_preview(lab2_spec):
    plan = build_manual_plan(lab2_spec, ALICE, {1: 0.8, 3: 0.28}, {}, "", blank_snapshot())
    edited = GradeSnapshot((ExistingCell(1, 0.5, "graded by someone else"), ExistingCell(3, None, "")), "")
    session = session_with({"alice": edited})
    with pytest.raises(SyncError, match="changed after Preview"):
        session.apply_plans([plan])
    assert session.book.writes == []
