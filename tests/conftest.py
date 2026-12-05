import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sync_grades import AssignmentSpec, CommentRecord, StandardEntry  # noqa: E402


# A small Gradebook Reference sheet (columns A:G) with two labs and two
# Miscellaneous items.
REFERENCE_ROWS = [
    ["", "Visualization", "", "Lab 2", 1.0],
    ["", "", "", "Lab 3", 1.0],
    ["", "GitHub", "", "Lab 2", 0.28],
    ["", "Miscellaneous", "", "Syllabus Quiz", 1.0],
    ["", "", "", "Peer Evaluation 1", 1.0],
    ["ADDITIONAL ASSIGNMENT COMMENTS"],
    ["", "", "", "Lab 2"],
    ["", "", "", "Lab 3"],
]


@pytest.fixture
def reference_rows():
    return [list(row) for row in REFERENCE_ROWS]


@pytest.fixture
def lab2_spec():
    return AssignmentSpec(
        assignment_name="Lab 2",
        standards=(
            StandardEntry("Visualization", 1.0, 1),
            StandardEntry("GitHub", 0.28, 3),
        ),
        additional_feedback_row=7,
    )


def make_comment(body, comment_id=1, author="grader", when="2026-10-01T12:00:00Z"):
    return CommentRecord(
        source="review_comment",
        comment_id=comment_id,
        author=author,
        body=body,
        url=f"https://github.com/org/repo/pull/1#comment-{comment_id}",
        created_at=when,
        updated_at=when,
    )
