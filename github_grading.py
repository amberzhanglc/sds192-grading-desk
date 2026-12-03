"""Turn GitHub Feedback PR comments into gradebook writes.

Comments tagged with a criterion give a score and a note; untagged ones are
shown as evidence only.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from manual_grading import (
    ClassroomTeam,
    GoogleGradebookSession,
    ManualGradePlan,
    StudentRecord,
    build_additional_feedback_plan,
    build_manual_plan,
)
from sync_grades import (
    AssignmentSpec,
    CommentRecord,
    GitHubAPI,
    SyncError,
    canonical_name,
    parse_grading_comments,
)


@dataclass(frozen=True)
class GitHubEvidence:
    author: str
    location: str
    body: str
    url: str
    is_grading_summary: bool


@dataclass(frozen=True)
class GitHubImportResult:
    student: StudentRecord
    status: str
    pull_request: int | None = None
    summary_url: str = ""
    grading_mode: str = ""
    warnings: tuple[str, ...] = ()
    evidence: tuple[GitHubEvidence, ...] = ()
    plan: ManualGradePlan | None = None


@dataclass(frozen=True)
class GroupGitHubResult:
    team: ClassroomTeam
    status: str
    pull_request: int | None = None
    pull_request_url: str = ""
    grading_mode: str = ""
    warnings: tuple[str, ...] = ()
    evidence: tuple[GitHubEvidence, ...] = ()
    plans: tuple[ManualGradePlan, ...] = ()


@dataclass(frozen=True)
class _ParsedImport:
    student: StudentRecord
    pull_request: int
    source: CommentRecord
    grading_mode: str
    scores: Mapping[int, float]
    notes: Mapping[int, str]
    additional_feedback: str
    warnings: tuple[str, ...]
    evidence: tuple[GitHubEvidence, ...]


def _location(comment: CommentRecord) -> str:
    if comment.path and comment.line is not None:
        return f"{comment.path}:{comment.line}"
    if comment.path:
        return comment.path
    if comment.source == "review":
        return "Review summary"
    return "Pull request conversation"


def _evidence_rows(
    comments: Sequence[CommentRecord],
    allowed_logins: Sequence[str],
    used_comments: Sequence[tuple[str, int]],
) -> tuple[GitHubEvidence, ...]:
    allowed = {login.casefold() for login in allowed_logins if login.strip()}
    used = set(used_comments)
    rows = []
    for comment in sorted(comments, key=lambda item: (item.timestamp, item.comment_id)):
        if comment.author.casefold() not in allowed:
            continue
        rows.append(
            GitHubEvidence(
                author=comment.author,
                location=_location(comment),
                body=comment.body.strip(),
                url=comment.url,
                is_grading_summary=(comment.source, comment.comment_id) in used,
            )
        )
    return tuple(rows)


def prepare_github_imports(
    github: GitHubAPI,
    gradebook: GoogleGradebookSession,
    config: Mapping[str, Any],
    spec: AssignmentSpec,
    students: Sequence[StudentRecord],
) -> list[GitHubImportResult]:
    """Read GitHub comments and build grade plans (read-only)."""
    organization = str(config.get("organization") or "").strip()
    allowed_logins = [
        str(login).strip() for login in config.get("allowed_grader_logins", []) if str(login).strip()
    ]
    if not organization:
        raise SyncError("GitHub organization is missing.")
    if not allowed_logins:
        raise SyncError("No allowed GitHub grader usernames are configured.")

    parsed_by_username: dict[str, _ParsedImport] = {}
    failures: dict[str, GitHubImportResult] = {}
    feedback_title = str(config.get("feedback_pr_title") or "Feedback")

    for student in students:
        key = student.username.casefold()
        if not student.worksheet:
            failures[key] = GitHubImportResult(student, "Student worksheet is missing.")
            continue
        try:
            pull_number = github.feedback_pr(
                organization, student.repository, feedback_title
            )
            if pull_number is None:
                raise SyncError(f"No {feedback_title!r} pull request was found.")
            comments = github.comments(organization, student.repository, pull_number)
            allowed = {item.casefold() for item in allowed_logins}
            grader_comments = [
                comment for comment in comments if comment.author.casefold() in allowed
            ]
            grading_mode, updates, additional, parser_warnings, used_comments = (
                parse_grading_comments(grader_comments, spec)
            )
            source_candidates = [
                comment
                for comment in grader_comments
                if (comment.source, comment.comment_id) in set(used_comments)
            ]
            source = max(
                source_candidates,
                key=lambda item: (item.timestamp, item.comment_id),
            )
            parsed_by_username[key] = _ParsedImport(
                student=student,
                pull_request=pull_number,
                source=source,
                grading_mode=grading_mode,
                scores={update.row: update.points for update in updates},
                notes={update.row: update.note for update in updates},
                additional_feedback=additional,
                warnings=tuple(parser_warnings),
                evidence=_evidence_rows(comments, allowed_logins, used_comments),
            )
        except SyncError as exc:
            failures[key] = GitHubImportResult(student, str(exc))

    snapshots = gradebook.read_snapshots(
        [item.student.worksheet for item in parsed_by_username.values() if item.student.worksheet],
        spec,
    )
    results: list[GitHubImportResult] = []
    for student in students:
        key = student.username.casefold()
        failure = failures.get(key)
        if failure is not None:
            results.append(failure)
            continue
        parsed = parsed_by_username[key]
        assert parsed.student.worksheet
        if parsed.grading_mode == "missing":
            plan = build_additional_feedback_plan(
                spec,
                parsed.student,
                parsed.additional_feedback,
                snapshots[parsed.student.worksheet],
            )
        else:
            plan = build_manual_plan(
                spec,
                parsed.student,
                parsed.scores,
                parsed.notes,
                parsed.additional_feedback,
                snapshots[parsed.student.worksheet],
            )
        results.append(
            GitHubImportResult(
                student=student,
                status="Ready",
                pull_request=parsed.pull_request,
                summary_url=parsed.source.url,
                grading_mode=parsed.grading_mode,
                warnings=parsed.warnings,
                evidence=parsed.evidence,
                plan=plan,
            )
        )
    return results


def prepare_group_github_import(
    github: GitHubAPI,
    gradebook: GoogleGradebookSession,
    config: Mapping[str, Any],
    spec: AssignmentSpec,
    team: ClassroomTeam,
    students: Sequence[StudentRecord],
    *,
    manual_scores: bool,
    excluded_standard_names: Sequence[str] = (),
) -> GroupGitHubResult:
    """Read one group repo and copy its grade to each member.

    Standards in ``excluded_standard_names`` are left for manual grading.
    """
    organization = str(config.get("organization") or "").strip()
    allowed_logins = [
        str(login).strip()
        for login in config.get("allowed_grader_logins", [])
        if str(login).strip()
    ]
    if not organization:
        raise SyncError("GitHub organization is missing.")
    if not allowed_logins:
        raise SyncError("No allowed GitHub grader usernames are configured.")
    if not students:
        raise SyncError(f"{team.name}: no active worksheet-backed group members were found.")

    excluded_keys = {canonical_name(name) for name in excluded_standard_names}
    import_spec = AssignmentSpec(
        assignment_name=spec.assignment_name,
        standards=tuple(
            entry
            for entry in spec.standards
            if canonical_name(entry.name) not in excluded_keys
        ),
        additional_feedback_row=spec.additional_feedback_row,
    )
    if not manual_scores and not import_spec.standards:
        return GroupGitHubResult(
            team=team,
            status=(
                "No GitHub-importable standards remain after preserving the configured "
                "manually graded standards."
            ),
        )

    feedback_title = str(config.get("feedback_pr_title") or "Feedback")
    pull_number = github.feedback_pr(organization, team.repository, feedback_title)
    if pull_number is None:
        return GroupGitHubResult(
            team=team,
            status=f"No {feedback_title!r} pull request was found.",
        )
    pull_url = f"https://github.com/{organization}/{team.repository}/pull/{pull_number}"
    comments = github.comments(organization, team.repository, pull_number)
    allowed = {item.casefold() for item in allowed_logins}
    grader_comments = [
        comment for comment in comments if comment.author.casefold() in allowed
    ]
    if manual_scores:
        evidence = _evidence_rows(comments, allowed_logins, ())
        status = "Ready for manual scoring"
        if not evidence:
            status = "No comments from an allowed grader were found; manual scoring is still available."
        return GroupGitHubResult(
            team=team,
            status=status,
            pull_request=pull_number,
            pull_request_url=pull_url,
            evidence=evidence,
        )

    try:
        grading_mode, updates, additional, parser_warnings, used_comments = (
            parse_grading_comments(
                grader_comments,
                import_spec,
                ignored_standard_names=excluded_standard_names,
            )
        )
    except SyncError as exc:
        return GroupGitHubResult(
            team=team,
            status=str(exc),
            pull_request=pull_number,
            pull_request_url=pull_url,
            evidence=_evidence_rows(comments, allowed_logins, ()),
        )

    worksheets = [student.worksheet for student in students if student.worksheet]
    if grading_mode == "missing" and import_spec.additional_feedback_row <= 0:
        return GroupGitHubResult(
            team=team,
            status=(
                "A Missing: comment cannot be imported because this assignment has no "
                "Additional Assignment Comments row."
            ),
            pull_request=pull_number,
            pull_request_url=pull_url,
            evidence=_evidence_rows(comments, allowed_logins, used_comments),
        )

    snapshots = gradebook.read_snapshots(worksheets, import_spec)
    scores = {update.row: update.points for update in updates}
    notes = {update.row: update.note for update in updates}
    plans: list[ManualGradePlan] = []
    for student in students:
        if not student.worksheet:
            continue
        group_student = StudentRecord(
            username=student.username,
            repository=team.repository,
            worksheet=student.worksheet,
            display_name=student.display_name,
        )
        if grading_mode == "missing":
            plan = build_additional_feedback_plan(
                import_spec,
                group_student,
                additional,
                snapshots[student.worksheet],
            )
        else:
            plan = build_manual_plan(
                import_spec,
                group_student,
                scores,
                notes,
                additional,
                snapshots[student.worksheet],
            )
        plans.append(plan)
    return GroupGitHubResult(
        team=team,
        status="Ready",
        pull_request=pull_number,
        pull_request_url=pull_url,
        grading_mode=grading_mode,
        warnings=tuple(parser_warnings),
        evidence=_evidence_rows(comments, allowed_logins, used_comments),
        plans=tuple(plans),
    )


def import_status_rows(results: Sequence[GitHubImportResult]) -> list[dict[str, Any]]:
    return [
        {
            "Student": result.student.label,
            "Repository": result.student.repository,
            "PR": result.pull_request,
            "Mode": result.grading_mode or "-",
            "Status": result.status,
            "Warnings": " ".join(result.warnings),
            "Summary": result.summary_url,
        }
        for result in results
    ]


def evidence_rows(results: Sequence[GitHubImportResult]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for result in results:
        for evidence in result.evidence:
            rows.append(
                {
                    "Student": result.student.label,
                    "Role": "Used for Sheet" if evidence.is_grading_summary else "Reference only",
                    "Location": evidence.location,
                    "Comment": evidence.body,
                    "Author": evidence.author,
                    "Link": evidence.url,
                }
            )
    return rows
