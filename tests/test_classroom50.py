import json

import pytest

from manual_grading import (
    ClassroomRosterEntry,
    assignment_is_classroom_ready,
    discover_students_from_roster,
    merge_classroom50_slugs,
    parse_classroom50_assignment_slugs,
    parse_classroom50_assignments,
    parse_classroom50_roster,
    parse_classroom50_teams,
)
from sync_grades import SyncError, assignment_slug

ASSIGNMENTS_JSON = json.dumps(
    {
        "assignments": [
            {"name": "Lab 2", "slug": "lab-2"},
            {"name": "Project1", "slug": "project1", "mode": "team"},
        ]
    }
)


def test_assignments_and_modes():
    parsed = parse_classroom50_assignments(ASSIGNMENTS_JSON)
    assert parsed["lab-2"].mode == "individual"
    assert parsed["project1"].mode == "team"
    assert parse_classroom50_assignment_slugs(ASSIGNMENTS_JSON) == {"lab2": "lab-2", "project1": "project1"}


def test_bad_assignments_file():
    with pytest.raises(SyncError):
        parse_classroom50_assignments("{not json")


def test_combined_label_uses_the_project_slug():
    manifest = parse_classroom50_assignment_slugs(ASSIGNMENTS_JSON)
    merged = merge_classroom50_slugs({}, ["Lab 2", "Project 1/Interview 1"], manifest)
    assert merged["assignment_slugs"] == {"Lab 2": "lab-2", "Project 1/Interview 1": "project1"}
    assert assignment_is_classroom_ready(merged, "Project 1/Interview 1", manifest)
    assert not assignment_is_classroom_ready(merged, "Lab 9", manifest)


def test_assignment_slug_falls_back_to_slugified_name():
    assert assignment_slug({"assignment_slugs": {"Lab 1": "lab1"}}, "lab 1") == "lab1"
    assert assignment_slug({}, "Lab 7") == "lab-7"


def test_teams_are_joined_to_repositories():
    teams = {
        "assignments": {
            "project-2": {
                "teams": [
                    {"slug": "project-2-team-10", "name": "Group 10", "members": ["dana"]},
                    {"slug": "project-2-team-2", "name": "Group 2", "members": ["alice", "bob"]},
                ]
            }
        }
    }
    scores = {
        "assignments": {
            "project-2": {
                "detected": [
                    {"team_slug": "project-2-team-2", "owner": "Group-2"},
                    {"team_slug": "project-2-team-7", "owner": "group-7", "member_usernames": ["erin"]},
                ]
            }
        }
    }
    groups = parse_classroom50_teams(json.dumps(teams), json.dumps(scores), "cls", "project-2")

    assert [g.name for g in groups][:2] == ["Group 2", "Group 10"]
    group2, group10, unlisted = groups
    assert group2.repository == "cls-project-2-group-2"
    assert group2.members == ("alice", "bob")
    assert group2.submission_detected
    assert group10.repository_owner == "group-10"
    assert not group10.submission_detected
    assert unlisted.members == ("erin",)
    assert not unlisted.assigned_name_available


def test_roster_and_student_discovery():
    roster = parse_classroom50_roster(
        "username,first_name,last_name,role\n"
        "alice,Alice,Example,student\n"
        "Bob,Bob,Sample,student\n"
        "grader1,Grace,Grader,ta\n"
    )
    assert roster[2] == ClassroomRosterEntry("grader1", "Grace", "Grader", "ta")

    config = {"classroom_slug": "cls", "assignment_slugs": {"Lab 2": "lab-2"}}
    worksheets = {"alice": "alice", "bob": "Bob"}
    students = discover_students_from_roster(roster, config, "Lab 2", worksheets)
    assert [(s.username, s.repository, s.worksheet) for s in students] == [
        ("alice", "cls-lab-2-alice", "alice"),
        ("Bob", "cls-lab-2-Bob", "Bob"),
    ]

    with_staff = discover_students_from_roster(roster, config, "Lab 2", worksheets, include_teaching_staff=True)
    grader = next(s for s in with_staff if s.username == "grader1")
    assert not grader.ready
