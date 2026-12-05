from conftest import make_comment
from github_grading import import_status_rows, prepare_github_imports, prepare_group_github_import
from manual_grading import ClassroomTeam, ExistingCell, GradeSnapshot, StudentRecord

CONFIG = {"organization": "org", "allowed_grader_logins": ["grader"]}


class FakeGitHub:
    def __init__(self, pulls, comments):
        self.pulls = pulls
        self.comment_map = comments

    def feedback_pr(self, organization, repository, title):
        return self.pulls.get(repository)

    def comments(self, organization, repository, pull_number):
        return self.comment_map.get(repository, [])


class FakeGradebook:
    def read_snapshots(self, titles, spec):
        return {
            title: GradeSnapshot(tuple(ExistingCell(s.row, None, "") for s in spec.standards), "")
            for title in titles
        }


def student(name, worksheet=True):
    return StudentRecord(name, f"cls-lab-2-{name}", name if worksheet else None, name.title())


def test_whole_class_in_one_pass(lab2_spec):
    github = FakeGitHub(
        pulls={"cls-lab-2-alice": 1, "cls-lab-2-carol": 1, "cls-lab-2-erin": 1},
        comments={
            "cls-lab-2-alice": [make_comment("GitHub: 0.2/0.28 Commit more often.")],
            "cls-lab-2-carol": [
                make_comment("Complete: Full credit.", 1, when="2026-10-01T12:00:00Z"),
                make_comment("Visualization: 0/1.0", 2, author="carol", when="2026-10-02T12:00:00Z"),
            ],
            "cls-lab-2-erin": [make_comment("Missing: No lab file.")],
        },
    )
    students = [student("alice"), student("bob"), student("carol"), student("dave", worksheet=False), student("erin")]

    results = prepare_github_imports(github, FakeGradebook(), CONFIG, lab2_spec, students)
    by_name = {r.student.username: r for r in results}

    assert [r.student.username for r in results] == ["alice", "bob", "carol", "dave", "erin"]

    alice = by_name["alice"]
    assert alice.status == "Ready"
    assert {u.row: u.points for u in alice.plan.updates} == {1: 1.0, 3: 0.2}

    assert by_name["bob"].plan is None
    assert "pull request" in by_name["bob"].status

    # carol's own comment is ignored, only the grader's counts
    carol = by_name["carol"]
    assert carol.grading_mode == "complete"
    assert {u.row: u.points for u in carol.plan.updates} == {1: 1.0, 3: 0.28}

    assert by_name["dave"].status == "Student worksheet is missing."

    erin = by_name["erin"]
    assert erin.grading_mode == "missing"
    assert erin.plan.updates == ()
    assert erin.plan.additional_feedback == "Missing: No lab file."

    rows = import_status_rows(results)
    assert [row["Status"] for row in rows].count("Ready") == 3


def project_team():
    return ClassroomTeam("project-2", "project-2-team-2", "Group 2", "group-2", "cls-project-2-group-2", ("alice", "bob"), True)


def test_group_grade_is_copied_to_each_member(lab2_spec):
    github = FakeGitHub(
        pulls={"cls-project-2-group-2": 1},
        comments={"cls-project-2-group-2": [make_comment("GitHub: 0.2/0.28 Commit more often.")]},
    )
    result = prepare_group_github_import(
        github, FakeGradebook(), CONFIG, lab2_spec, project_team(),
        [student("alice"), student("bob")], manual_scores=False,
    )

    assert result.status == "Ready"
    assert [p.worksheet for p in result.plans] == ["alice", "bob"]
    for plan in result.plans:
        assert plan.repository == "cls-project-2-group-2"
        assert {u.row: u.points for u in plan.updates} == {1: 1.0, 3: 0.2}


def test_group_import_leaves_hand_graded_criteria_alone(lab2_spec):
    github = FakeGitHub(
        pulls={"cls-project-2-group-2": 1},
        comments={"cls-project-2-group-2": [make_comment("Visualization: 0.5/1.0 Individual part.\nGitHub: 0.2/0.28")]},
    )
    result = prepare_group_github_import(
        github, FakeGradebook(), CONFIG, lab2_spec, project_team(),
        [student("alice"), student("bob")], manual_scores=False,
        excluded_standard_names=["Visualization"],
    )

    assert result.status == "Ready"
    for plan in result.plans:
        assert {u.row for u in plan.updates} == {3}
