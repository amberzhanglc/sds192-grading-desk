"""Grading logic for the SDS192 grading desk (no Streamlit code here)."""

from __future__ import annotations

import base64
import csv
import io
import json
import math
import re
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, replace
from typing import Any, Mapping, Sequence

from sync_grades import (
    AssignmentSpec,
    CellUpdate,
    GitHubAPI,
    StandardEntry,
    SyncError,
    assignment_slug,
    canonical_name,
    numeric,
)


SPREADSHEET_ID_RE = re.compile(r"/spreadsheets/d/([a-zA-Z0-9_-]+)")
GID_RE = re.compile(r"(?:[#?&]|\b)gid=(\d+)")


@dataclass(frozen=True)
class StudentRecord:
    username: str
    repository: str
    worksheet: str | None
    display_name: str = ""

    @property
    def ready(self) -> bool:
        return self.worksheet is not None

    @property
    def label(self) -> str:
        if self.display_name:
            return f"{self.display_name} ({self.username})"
        return self.username


@dataclass(frozen=True)
class ClassroomRosterEntry:
    username: str
    first_name: str
    last_name: str
    role: str

    @property
    def display_name(self) -> str:
        return " ".join(part for part in (self.first_name, self.last_name) if part).strip()


@dataclass(frozen=True)
class ClassroomAssignment:
    name: str
    slug: str
    mode: str


@dataclass(frozen=True)
class ClassroomTeam:
    """One Classroom 50 group joined to its actual GitHub repository."""

    assignment_slug: str
    team_slug: str
    name: str
    repository_owner: str
    repository: str
    members: tuple[str, ...]
    submission_detected: bool
    assigned_name_available: bool = True

    @property
    def label(self) -> str:
        members = ", ".join(self.members) if self.members else "members unavailable"
        return f"{self.name} - {members}"


@dataclass(frozen=True)
class ExistingCell:
    row: int
    points: Any
    note: str


@dataclass(frozen=True)
class GradeSnapshot:
    cells: tuple[ExistingCell, ...]
    additional_feedback: str


@dataclass(frozen=True)
class ManualGradePlan:
    assignment_name: str
    username: str
    repository: str
    worksheet: str
    updates: tuple[CellUpdate, ...]
    additional_feedback_row: int
    additional_feedback: str
    previous: GradeSnapshot


def extract_spreadsheet_id(value: str) -> str:
    """Accept either a Google Sheets URL or a bare spreadsheet id."""
    cleaned = str(value or "").strip()
    if not cleaned:
        raise SyncError("Please enter a Google Sheet URL or spreadsheet ID.")
    match = SPREADSHEET_ID_RE.search(cleaned)
    spreadsheet_id = match.group(1) if match else cleaned
    if not re.fullmatch(r"[a-zA-Z0-9_-]{20,}", spreadsheet_id):
        raise SyncError("That does not look like a valid Google Sheet URL or spreadsheet ID.")
    return spreadsheet_id


def list_assignment_names(rows: Sequence[Sequence[Any]]) -> list[str]:
    """Assignments under ADDITIONAL ASSIGNMENT COMMENTS, in sheet order."""
    output: list[str] = []
    seen: set[str] = set()
    in_additional_section = False
    for raw_row in rows:
        row = list(raw_row) + [None] * max(0, 7 - len(raw_row))
        if canonical_name(row[0]) == canonical_name("ADDITIONAL ASSIGNMENT COMMENTS"):
            in_additional_section = True
            continue
        if not in_additional_section:
            continue
        name = str(row[3] or "").strip()
        if not name:
            continue
        key = canonical_name(name)
        if key not in seen:
            output.append(name)
            seen.add(key)
    return output


def list_miscellaneous_items(rows: Sequence[Sequence[Any]]) -> list[str]:
    """Scoreable items under the Miscellaneous standard (graded via quick score)."""
    output: list[str] = []
    seen: set[str] = set()
    current_standard = ""
    for raw_row in rows:
        row = list(raw_row) + [None] * max(0, 7 - len(raw_row))
        if canonical_name(row[0]) == canonical_name("ADDITIONAL ASSIGNMENT COMMENTS"):
            break
        if str(row[1] or "").strip():
            current_standard = str(row[1]).strip()
        if canonical_name(current_standard) != canonical_name("Miscellaneous"):
            continue
        name = str(row[3] or "").strip()
        points = numeric(row[4])
        if not name or points is None or points < 0:
            continue
        key = canonical_name(name)
        if key not in seen:
            output.append(name)
            seen.add(key)
    return output


def build_miscellaneous_spec(
    rows: Sequence[Sequence[Any]], assignment_name: str
) -> AssignmentSpec:
    """One-row spec for a Miscellaneous item. additional_feedback_row=0 means no feedback cell."""
    target = canonical_name(assignment_name)
    current_standard = ""
    matches = []
    for row_number, raw_row in enumerate(rows, start=1):
        row = list(raw_row) + [None] * max(0, 7 - len(raw_row))
        if canonical_name(row[0]) == canonical_name("ADDITIONAL ASSIGNMENT COMMENTS"):
            break
        if str(row[1] or "").strip():
            current_standard = str(row[1]).strip()
        if canonical_name(current_standard) != canonical_name("Miscellaneous"):
            continue
        if canonical_name(row[3]) != target:
            continue
        points = numeric(row[4])
        if points is None or points < 0:
            raise SyncError(
                f"{assignment_name}: row {row_number} has invalid Points Possible in column E: {row[4]!r}."
            )

        matches.append(StandardEntry(current_standard, points, row_number))
    if len(matches) != 1:
        raise SyncError(
            f"Expected exactly one Miscellaneous row for {assignment_name!r}; found {len(matches)}."
        )
    return AssignmentSpec(
        assignment_name=assignment_name,
        standards=tuple(matches),
        additional_feedback_row=0,
    )


def repository_prefix(config: Mapping[str, Any], assignment_name: str) -> str:
    classroom = str(config.get("classroom_slug") or "").strip().casefold()
    if not classroom:
        raise SyncError("Classroom slug is missing.")
    return f"{classroom}-{assignment_slug(dict(config), assignment_name)}-"


def assignment_is_classroom_ready(
    config: Mapping[str, Any],
    assignment_name: str,
    manifest_slugs: Mapping[str, str],
) -> bool:
    """True if the assignment maps to a live Classroom 50 assignment.

    Combined labels like ``Project 1/Interview 1`` use the project's repos, so
    the assignment_slugs mapping wins over the display name.
    """
    canonical = canonical_name(assignment_name)
    if canonical in manifest_slugs:
        return True
    source_slug = assignment_slug(dict(config), assignment_name)
    live_slugs = {
        str(slug or "").strip().casefold()
        for slug in manifest_slugs.values()
        if str(slug or "").strip()
    }
    return source_slug in live_slugs


def download_public_classroom50_file(config: Mapping[str, Any], filename: str) -> str:
    """Download one file from the course's public Classroom 50 config repo."""
    organization = str(config.get("organization") or "").strip()
    classroom = str(config.get("classroom_slug") or "").strip()
    repository = str(config.get("classroom50_config_repo") or "classroom50").strip()
    branch = str(config.get("classroom50_config_branch") or "main").strip()
    path = "/".join(
        urllib.parse.quote(piece, safe="") for piece in (classroom, filename)
    )
    url = (
        f"https://api.github.com/repos/{urllib.parse.quote(organization, safe='')}/"
        f"{urllib.parse.quote(repository, safe='')}/contents/{path}?"
        + urllib.parse.urlencode({"ref": branch})
    )
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "sds192-local-grading-desk",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            item = json.load(response)
        if not isinstance(item, Mapping) or item.get("encoding") != "base64":
            raise ValueError("GitHub did not return base64 file content")
        return base64.b64decode(str(item.get("content") or ""), validate=False).decode("utf-8")
    except Exception as exc:
        raise SyncError(
            f"Could not read public Classroom 50 file {filename!r}. Details: {exc}"
        ) from exc


def parse_classroom50_assignments(raw_json: str) -> dict[str, ClassroomAssignment]:
    try:
        payload = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise SyncError(f"Classroom 50 assignments.json is invalid: {exc}") from exc
    assignments = payload.get("assignments")
    if not isinstance(assignments, list):
        raise SyncError("Classroom 50 assignments.json has no assignments list.")
    output: dict[str, ClassroomAssignment] = {}
    for item in assignments:
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("name") or "").strip()
        slug = str(item.get("slug") or "").strip().casefold()
        if name and slug:
            output[slug] = ClassroomAssignment(
                name=name,
                slug=slug,
                mode=str(item.get("mode") or "individual").strip().casefold(),
            )
    return output


def parse_classroom50_assignment_slugs(raw_json: str) -> dict[str, str]:
    return {
        canonical_name(item.name): item.slug
        for item in parse_classroom50_assignments(raw_json).values()
    }


def assignment_classroom_mode(
    config: Mapping[str, Any],
    assignment_name: str,
    assignments_by_slug: Mapping[str, ClassroomAssignment],
) -> str:
    slug = assignment_slug(dict(config), assignment_name).casefold()
    assignment = assignments_by_slug.get(slug)
    return assignment.mode if assignment else "individual"


def _repository_owner_from_team_slug(team_slug: str) -> str:
    match = re.search(r"-(\d+)$", team_slug)
    return f"group-{match.group(1)}" if match else ""


def _natural_group_key(team: ClassroomTeam) -> tuple[str, int, str]:
    match = re.search(r"(\d+)\s*$", team.name)
    number = int(match.group(1)) if match else 10**9
    prefix = team.name[: match.start()] if match else team.name
    return (prefix.casefold(), number, team.name.casefold())


def parse_classroom50_teams(
    raw_teams_json: str,
    raw_scores_json: str,
    classroom_slug: str,
    assignment_slug_value: str,
) -> list[ClassroomTeam]:
    """Match team names (teams.json) to repo owners (scores.json) by team_slug."""
    try:
        teams_payload = json.loads(raw_teams_json)
        scores_payload = json.loads(raw_scores_json)
    except json.JSONDecodeError as exc:
        raise SyncError(f"Classroom 50 team configuration is invalid: {exc}") from exc

    slug = str(assignment_slug_value or "").strip().casefold()
    classroom = str(classroom_slug or "").strip().casefold()
    if not slug or not classroom:
        raise SyncError("Classroom slug and assignment slug are required for group assignments.")

    team_assignment = (teams_payload.get("assignments") or {}).get(slug, {})
    score_assignment = (scores_payload.get("assignments") or {}).get(slug, {})
    raw_teams = team_assignment.get("teams", []) if isinstance(team_assignment, Mapping) else []
    raw_detected = (
        score_assignment.get("detected", []) if isinstance(score_assignment, Mapping) else []
    )
    if not isinstance(raw_teams, list) or not isinstance(raw_detected, list):
        raise SyncError(f"Classroom 50 group data for {slug!r} has an unexpected shape.")

    detected_by_team: dict[str, Mapping[str, Any]] = {}
    for item in raw_detected:
        if not isinstance(item, Mapping):
            continue
        team_slug = str(item.get("team_slug") or "").strip()
        if team_slug:
            detected_by_team[team_slug] = item

    groups: list[ClassroomTeam] = []
    seen_team_slugs: set[str] = set()
    for item in raw_teams:
        if not isinstance(item, Mapping):
            continue
        team_slug = str(item.get("slug") or "").strip()
        name = str(item.get("name") or "").strip()
        members = tuple(
            str(member).strip()
            for member in item.get("members", [])
            if str(member).strip()
        )
        if not team_slug or not name:
            continue
        detected = detected_by_team.get(team_slug)
        owner = str((detected or {}).get("owner") or "").strip().casefold()
        if not owner:
            owner = _repository_owner_from_team_slug(team_slug)
        if not owner:
            continue
        groups.append(
            ClassroomTeam(
                assignment_slug=slug,
                team_slug=team_slug,
                name=name,
                repository_owner=owner,
                repository=f"{classroom}-{slug}-{owner}",
                members=members,
                submission_detected=detected is not None,
            )
        )
        seen_team_slugs.add(team_slug)

    # submission exists but teams.json doesn't list it yet; show it without a group number
    for team_slug, detected in detected_by_team.items():
        if team_slug in seen_team_slugs:
            continue
        owner = str(detected.get("owner") or "").strip().casefold()
        if not owner:
            continue
        members = tuple(
            str(member).strip()
            for member in detected.get("member_usernames", [])
            if str(member).strip()
        )
        groups.append(
            ClassroomTeam(
                assignment_slug=slug,
                team_slug=team_slug,
                name=f"{owner} (assigned group name unavailable)",
                repository_owner=owner,
                repository=f"{classroom}-{slug}-{owner}",
                members=members,
                submission_detected=True,
                assigned_name_available=False,
            )
        )
    return sorted(groups, key=_natural_group_key)


def resolve_classroom50_team_names(
    github: GitHubAPI,
    organization: str,
    teams: Sequence[ClassroomTeam],
) -> list[ClassroomTeam]:
    """Fill in missing team names from the GitHub Team description (JSON)."""
    resolved: list[ClassroomTeam] = []
    for team in teams:
        if team.assigned_name_available:
            resolved.append(team)
            continue
        try:
            payload = github.get(
                f"/orgs/{urllib.parse.quote(organization, safe='')}/teams/"
                f"{urllib.parse.quote(team.team_slug, safe='')}"
            )
            description = json.loads(str(payload.get("description") or ""))
            name = str(description.get("name") or "").strip()
        except (SyncError, AttributeError, json.JSONDecodeError):
            name = ""
        if name:
            resolved.append(
                replace(team, name=name, assigned_name_available=True)
            )
        else:
            resolved.append(team)
    return sorted(resolved, key=_natural_group_key)


def parse_classroom50_roster(raw_csv: str) -> list[ClassroomRosterEntry]:
    try:
        rows = list(csv.DictReader(io.StringIO(raw_csv)))
    except csv.Error as exc:
        raise SyncError(f"Classroom 50 roster.csv is invalid: {exc}") from exc
    if not rows and "username" not in (raw_csv.splitlines()[0] if raw_csv else ""):
        raise SyncError("Classroom 50 roster.csv has no readable header.")
    output: list[ClassroomRosterEntry] = []
    for row in rows:
        username = str(row.get("username") or "").strip()
        if not username:
            continue
        output.append(
            ClassroomRosterEntry(
                username=username,
                first_name=str(row.get("first_name") or "").strip(),
                last_name=str(row.get("last_name") or "").strip(),
                role=str(row.get("role") or "").strip().casefold(),
            )
        )
    return output


def merge_classroom50_slugs(
    config: Mapping[str, Any], assignment_names: Sequence[str], manifest_slugs: Mapping[str, str]
) -> dict[str, Any]:
    """Prefer slugs from the live Classroom 50 manifest.

    For labels like ``Project 1/Interview 1`` use the first part that exists
    in the manifest.
    """
    merged = dict(config)
    assignment_slugs = dict(config.get("assignment_slugs") or {})
    for name in assignment_names:
        live_slug = manifest_slugs.get(canonical_name(name))
        if not live_slug:
            for component in str(name).split("/"):
                live_slug = manifest_slugs.get(canonical_name(component))
                if live_slug:
                    break
        if live_slug:
            assignment_slugs[name] = live_slug
    merged["assignment_slugs"] = assignment_slugs
    return merged


def discover_students_from_roster(
    roster: Sequence[ClassroomRosterEntry],
    config: Mapping[str, Any],
    assignment_name: str,
    worksheet_titles: Mapping[str, str],
    display_names: Mapping[str, str] | None = None,
    include_teaching_staff: bool = False,
) -> list[StudentRecord]:
    """Build grading targets from Classroom 50's public roster, without a token."""
    prefix = repository_prefix(config, assignment_name)
    names = {key.casefold(): value for key, value in (display_names or {}).items()}
    students: list[StudentRecord] = []
    for entry in roster:
        if not include_teaching_staff and entry.role != "student":
            continue
        display_name = names.get(entry.username.casefold()) or entry.display_name
        students.append(
            StudentRecord(
                username=entry.username,
                repository=f"{prefix}{entry.username}",
                worksheet=worksheet_titles.get(entry.username.casefold()),
                display_name=display_name,
            )
        )
    return sorted(students, key=lambda item: (item.display_name or item.username).casefold())


def discover_gradebook_students_from_roster(
    roster: Sequence[ClassroomRosterEntry],
    worksheet_titles: Mapping[str, str],
    display_names: Mapping[str, str] | None = None,
    include_teaching_staff: bool = False,
) -> list[StudentRecord]:
    """Build worksheet-backed targets without requiring a Classroom assignment."""
    names = {key.casefold(): value for key, value in (display_names or {}).items()}
    students: list[StudentRecord] = []
    for entry in roster:
        if not include_teaching_staff and entry.role != "student":
            continue
        display_name = names.get(entry.username.casefold()) or entry.display_name
        students.append(
            StudentRecord(
                username=entry.username,
                repository="",
                worksheet=worksheet_titles.get(entry.username.casefold()),
                display_name=display_name,
            )
        )
    return sorted(students, key=lambda item: (item.display_name or item.username).casefold())


def _validated_points(value: Any, maximum: float, standard_name: str) -> float:
    points = numeric(value)
    if points is None:
        raise SyncError(f"{standard_name}: score must be a number.")
    if points < 0 or points > maximum:
        raise SyncError(f"{standard_name}: score must be between 0 and {maximum:g}.")
    return points


def build_manual_plan(
    spec: AssignmentSpec,
    student: StudentRecord,
    scores_by_row: Mapping[int, Any],
    notes_by_row: Mapping[int, Any],
    additional_feedback: Any,
    previous: GradeSnapshot,
) -> ManualGradePlan:
    if not student.worksheet:
        raise SyncError(f"{student.username}: no matching student worksheet was found.")
    expected_rows = {entry.row for entry in spec.standards}
    if set(scores_by_row) != expected_rows:
        raise SyncError("The grading form does not match the current Gradebook Reference rows. Reload it.")

    updates: list[CellUpdate] = []
    for entry in spec.standards:
        points = _validated_points(scores_by_row[entry.row], entry.points_possible, entry.name)
        note = str(notes_by_row.get(entry.row, "") or "").strip()
        updates.append(CellUpdate(row=entry.row, points=points, note=note))

    return ManualGradePlan(
        assignment_name=spec.assignment_name,
        username=student.username,
        repository=student.repository,
        worksheet=student.worksheet,
        updates=tuple(updates),
        additional_feedback_row=spec.additional_feedback_row,
        additional_feedback=str(additional_feedback or "").strip(),
        previous=previous,
    )


def build_quick_score_plan(
    spec: AssignmentSpec,
    student: StudentRecord,
    points: Any,
    note: Any,
    previous: GradeSnapshot,
) -> ManualGradePlan:
    """Build a plan that changes one Miscellaneous score/comment row only."""
    if not student.worksheet:
        raise SyncError(f"{student.username}: no matching student worksheet was found.")
    if len(spec.standards) != 1 or spec.additional_feedback_row != 0:
        raise SyncError("Quick score entry requires exactly one Miscellaneous row.")
    entry = spec.standards[0]
    validated = _validated_points(points, entry.points_possible, entry.name)
    return ManualGradePlan(
        assignment_name=spec.assignment_name,
        username=student.username,
        repository=student.repository,
        worksheet=student.worksheet,
        updates=(
            CellUpdate(
                row=entry.row,
                points=validated,
                note=str(note or "").strip(),
            ),
        ),
        additional_feedback_row=0,
        additional_feedback="",
        previous=previous,
    )


def build_additional_feedback_plan(
    spec: AssignmentSpec,
    student: StudentRecord,
    additional_feedback: Any,
    previous: GradeSnapshot,
) -> ManualGradePlan:
    """Build a plan that changes only the assignment-level feedback cell."""
    if not student.worksheet:
        raise SyncError(f"{student.username}: no matching student worksheet was found.")
    return ManualGradePlan(
        assignment_name=spec.assignment_name,
        username=student.username,
        repository=student.repository,
        worksheet=student.worksheet,
        updates=(),
        additional_feedback_row=spec.additional_feedback_row,
        additional_feedback=str(additional_feedback or "").strip(),
        previous=previous,
    )


def _normalized_cell_value(value: Any) -> Any:
    if value is None or value == "":
        return None
    number = numeric(value)
    if number is not None:
        return number
    return str(value).strip()


def snapshots_equal(left: GradeSnapshot, right: GradeSnapshot) -> bool:
    if len(left.cells) != len(right.cells):
        return False
    for a, b in zip(left.cells, right.cells):
        if a.row != b.row:
            return False
        if _normalized_cell_value(a.points) != _normalized_cell_value(b.points):
            return False
        if str(a.note or "").strip() != str(b.note or "").strip():
            return False
    return str(left.additional_feedback or "").strip() == str(right.additional_feedback or "").strip()


def preview_rows(plans: Sequence[ManualGradePlan], spec: AssignmentSpec) -> list[dict[str, Any]]:
    standard_by_row = {entry.row: entry for entry in spec.standards}
    output: list[dict[str, Any]] = []
    for plan in plans:
        previous_by_row = {cell.row: cell for cell in plan.previous.cells}
        for update in plan.updates:
            entry = standard_by_row[update.row]
            old = previous_by_row[update.row]
            output.append(
                {
                    "Student": plan.username,
                    "Standard": entry.name,
                    "Cells": f"F{update.row}:G{update.row}",
                    "Current score": old.points,
                    "New score": update.points,
                    "Max": entry.points_possible,
                    "Current comment": old.note,
                    "New comment": update.note,
                }
            )
        if plan.additional_feedback_row > 0:
            output.append(
                {
                    "Student": plan.username,
                    "Standard": "Additional Feedback",
                    "Cells": f"G{plan.additional_feedback_row}",
                    "Current score": None,
                    "New score": None,
                    "Max": None,
                    "Current comment": plan.previous.additional_feedback,
                    "New comment": plan.additional_feedback,
                }
            )
    return output


class GoogleGradebookSession:
    """A live Google Sheets session created from an in-memory JSON key."""

    def __init__(self, credentials_info: Mapping[str, Any], spreadsheet_id_or_url: str):
        try:
            import gspread
        except ImportError as exc:
            raise SyncError("gspread is not installed. Install requirements.txt first.") from exc
        if not isinstance(credentials_info, Mapping) or not credentials_info.get("client_email"):
            raise SyncError("The uploaded file is not a valid Google service-account JSON key.")
        spreadsheet_id = extract_spreadsheet_id(spreadsheet_id_or_url)
        try:
            client = gspread.service_account_from_dict(dict(credentials_info))
        except Exception as exc:
            raise SyncError(f"Google rejected the uploaded service-account JSON key: {exc}") from exc
        try:
            self.book = client.open_by_key(spreadsheet_id)
        except gspread.exceptions.SpreadsheetNotFound as exc:
            client_email = str(credentials_info.get("client_email") or "")
            raise SyncError(
                f"Spreadsheet {spreadsheet_id} not found. Check the ID and that it's shared "
                f"with {client_email}."
            ) from exc
        except Exception as exc:
            raise SyncError(
                "Could not open the Google Sheet. Confirm that the sheet is shared with the JSON file's "
                f"client_email as Editor. Details: {exc}"
            ) from exc

    @property
    def title(self) -> str:
        return self.book.title

    def reference_rows(self, worksheet_name: str) -> list[list[Any]]:
        try:
            worksheet = self.book.worksheet(worksheet_name)
            return worksheet.get("A:G", value_render_option="UNFORMATTED_VALUE")
        except Exception as exc:
            raise SyncError(f"Could not read worksheet {worksheet_name!r}: {exc}") from exc

    def worksheet_title_map(self) -> dict[str, str]:
        return {worksheet.title.casefold(): worksheet.title for worksheet in self.book.worksheets()}

    def student_display_names(self, gradelog_name: str = "Class Gradelog Template") -> dict[str, str]:
        """Best-effort mapping from username tabs to names via gradebook-link gids."""
        try:
            worksheets = self.book.worksheets()
            by_gid = {str(worksheet.id): worksheet.title for worksheet in worksheets}
            log = self.book.worksheet(gradelog_name)
            rows = log.get("B:C", value_render_option="FORMULA")
        except Exception:
            return {}
        output: dict[str, str] = {}
        for row in rows:
            padded = list(row) + [""] * max(0, 2 - len(row))
            name, link_or_formula = str(padded[0] or "").strip(), str(padded[1] or "")
            match = GID_RE.search(link_or_formula)
            if not name or not match:
                continue
            worksheet_title = by_gid.get(match.group(1))
            if worksheet_title:
                output[worksheet_title.casefold()] = name
        return output

    def gradelog_contact_source(
        self, gradelog_name: str = "Class Gradelog Template"
    ) -> tuple[list[list[Any]], dict[str, str]]:
        """Return Class Gradelog B:D formulas and worksheet titles keyed by gid."""
        try:
            worksheets = self.book.worksheets()
            worksheet_titles_by_gid = {
                str(worksheet.id): worksheet.title for worksheet in worksheets
            }
            log = self.book.worksheet(gradelog_name)
            rows = log.get("B:D", value_render_option="FORMULA")
        except Exception as exc:
            raise SyncError(f"Could not read worksheet {gradelog_name!r}: {exc}") from exc
        return rows, worksheet_titles_by_gid

    @staticmethod
    def _snapshot_from_blocks(
        spec: AssignmentSpec, blocks: Sequence[Sequence[Sequence[Any]]]
    ) -> GradeSnapshot:
        cells: list[ExistingCell] = []
        standard_blocks = blocks[:-1] if spec.additional_feedback_row > 0 else blocks
        for entry, block in zip(spec.standards, standard_blocks):
            row = block[0] if block else []
            points = row[0] if len(row) > 0 else None
            note = str(row[1] if len(row) > 1 else "")
            cells.append(ExistingCell(entry.row, points, note))
        additional_block = blocks[-1] if spec.additional_feedback_row > 0 and blocks else []
        additional_row = additional_block[0] if additional_block else []
        additional = str(additional_row[0] if additional_row else "")
        return GradeSnapshot(tuple(cells), additional)

    @staticmethod
    def _is_read_quota_error(exc: Exception) -> bool:
        message = str(exc).casefold()
        return (
            "[429]" in message
            or "quota exceeded" in message
            or "resource_exhausted" in message
            or "rate limit" in message
        )

    def _values_batch_get_with_retry(self, ranges: list[str]) -> Mapping[str, Any]:
        delays = (0, 1, 2, 4)
        for attempt, delay in enumerate(delays):
            if delay:
                time.sleep(delay)
            try:
                return self.book.values_batch_get(
                    ranges,
                    params={"valueRenderOption": "UNFORMATTED_VALUE"},
                )
            except Exception as exc:
                if not self._is_read_quota_error(exc) or attempt == len(delays) - 1:
                    raise
        raise RuntimeError("Google Sheets batch read retry loop ended unexpectedly.")

    def read_snapshots(
        self, worksheet_titles: Sequence[str], spec: AssignmentSpec
    ) -> dict[str, GradeSnapshot]:
        """Read many student worksheets in one Google Sheets API request."""
        titles = list(dict.fromkeys(str(title).strip() for title in worksheet_titles if str(title).strip()))
        if not titles:
            return {}

        ranges: list[str] = []
        ranges_per_sheet = len(spec.standards) + (1 if spec.additional_feedback_row > 0 else 0)
        for title in titles:
            quoted = title.replace("'", "''")
            ranges.extend(f"'{quoted}'!F{entry.row}:G{entry.row}" for entry in spec.standards)
            if spec.additional_feedback_row > 0:
                ranges.append(f"'{quoted}'!G{spec.additional_feedback_row}")

        try:
            response = self._values_batch_get_with_retry(ranges)
        except Exception as exc:
            if self._is_read_quota_error(exc):
                raise SyncError(
                    "Google Sheets is temporarily limiting reads. Wait about one minute and try "
                    "again. No Slack messages were sent."
                ) from exc
            raise SyncError(f"Could not read student worksheets: {exc}") from exc

        value_ranges = response.get("valueRanges") if isinstance(response, Mapping) else None
        if not isinstance(value_ranges, list):
            raise SyncError("Google Sheets returned an unreadable batch response.")
        padded = list(value_ranges) + [{}] * max(0, len(ranges) - len(value_ranges))

        snapshots: dict[str, GradeSnapshot] = {}
        for index, title in enumerate(titles):
            start = index * ranges_per_sheet
            entries = padded[start : start + ranges_per_sheet]
            blocks = [
                entry.get("values", []) if isinstance(entry, Mapping) else []
                for entry in entries
            ]
            snapshots[title] = self._snapshot_from_blocks(spec, blocks)
        return snapshots

    def apply_plans(self, plans: Sequence[ManualGradePlan]) -> None:
        if not plans:
            raise SyncError("There is no grading plan to write.")

        # check everyone before writing anything, so a stale preview can't
        # overwrite another grader's edits
        stale: list[str] = []
        first = plans[0]
        previous_rows = sorted(
            {cell.row for plan in plans for cell in plan.previous.cells}
        )
        snapshot_spec = AssignmentSpec(
            assignment_name=first.assignment_name,
            standards=tuple(
                # Only the row is needed by read_snapshots here.
                _standard_stub(row) for row in previous_rows
            ),
            additional_feedback_row=first.additional_feedback_row,
        )
        live_snapshots = self.read_snapshots(
            [plan.worksheet for plan in plans], snapshot_spec
        )
        for plan in plans:
            live = live_snapshots[plan.worksheet]
            if not snapshots_equal(live, plan.previous):
                stale.append(plan.username)
        if stale:
            raise SyncError(
                "Google Sheet changed after Preview for: " + ", ".join(stale) + ". Reload and preview again."
            )

        data: list[dict[str, Any]] = []
        for plan in plans:
            quoted_sheet = plan.worksheet.replace("'", "''")
            for update in plan.updates:
                data.append(
                    {
                        "range": f"'{quoted_sheet}'!F{update.row}:G{update.row}",
                        "values": [[update.points, update.note]],
                    }
                )
            if plan.additional_feedback_row > 0:
                data.append(
                    {
                        "range": f"'{quoted_sheet}'!G{plan.additional_feedback_row}",
                        "values": [[plan.additional_feedback]],
                    }
                )
        try:
            self.book.values_batch_update(
                {"valueInputOption": "USER_ENTERED", "data": data}
            )
        except Exception as exc:
            raise SyncError(f"Google Sheets rejected the write: {exc}") from exc


def _standard_stub(row: int):
    """Create the minimal StandardEntry needed for a stale-preview check."""
    return StandardEntry(name=f"row-{row}", points_possible=math.inf, row=row)
