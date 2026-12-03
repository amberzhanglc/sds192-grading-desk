"""Shared parsing and gradebook helpers: config, GitHub API, comment parsing."""

from __future__ import annotations

import json
import math
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Sequence


DEFAULT_API = "https://api.github.com"
POINT_TOLERANCE = 0.0001


class SyncError(RuntimeError):
    """A user-correctable sync error."""


@dataclass(frozen=True)
class StandardEntry:
    name: str
    points_possible: float
    row: int


@dataclass(frozen=True)
class AssignmentSpec:
    assignment_name: str
    standards: tuple[StandardEntry, ...]
    additional_feedback_row: int


@dataclass(frozen=True)
class CommentRecord:
    source: str
    comment_id: int
    author: str
    body: str
    url: str
    created_at: str
    updated_at: str
    path: str = ""
    line: int | None = None

    @property
    def timestamp(self) -> datetime:
        raw = self.updated_at or self.created_at
        if not raw:
            return datetime.min.replace(tzinfo=timezone.utc)
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))


@dataclass(frozen=True)
class CellUpdate:
    row: int
    points: float
    note: str


def canonical_name(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").casefold())


def slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.casefold()).strip("-")
    if not slug:
        raise SyncError(f"Cannot make a repository slug from {value!r}.")
    return slug


def numeric(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        result = float(value)
        return result if math.isfinite(result) else None
    if isinstance(value, str):
        try:
            result = float(value.strip())
        except ValueError:
            return None
        return result if math.isfinite(result) else None
    return None


def build_assignment_spec(
    rows: Sequence[Sequence[Any]],
    assignment_name: str,
    *,
    include_additional_feedback: bool = True,
) -> AssignmentSpec:
    """Build an assignment map from Gradebook Reference columns A:G."""
    target = canonical_name(assignment_name)
    in_additional_section = False
    current_standard: str | None = None
    standards: list[StandardEntry] = []
    additional_rows: list[int] = []

    for row_number, raw_row in enumerate(rows, start=1):
        row = list(raw_row) + [None] * max(0, 7 - len(raw_row))
        col_a, col_b, _, col_d, col_e, _, _ = row[:7]
        if canonical_name(col_a) == canonical_name("ADDITIONAL ASSIGNMENT COMMENTS"):
            in_additional_section = True
            current_standard = None
            continue

        if not in_additional_section and str(col_b or "").strip():
            current_standard = str(col_b).strip()

        if canonical_name(col_d) != target:
            continue

        if in_additional_section:
            additional_rows.append(row_number)
            continue

        points = numeric(col_e)
        if not current_standard:
            raise SyncError(
                f"{assignment_name}: row {row_number} matches the assignment but has no standard heading in column B."
            )
        if points is None or points < 0:
            raise SyncError(
                f"{assignment_name}: row {row_number} has invalid Points Possible in column E: {col_e!r}."
            )
        standards.append(StandardEntry(current_standard, points, row_number))

    if not standards:
        raise SyncError(
            f"No standards for {assignment_name!r} were found in Gradebook Reference column D."
        )
    if include_additional_feedback and len(additional_rows) != 1:
        raise SyncError(
            f"Expected exactly one Additional Assignment Comments row for {assignment_name!r}; "
            f"found {len(additional_rows)}."
        )

    names = [canonical_name(entry.name) for entry in standards]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        raise SyncError(f"Duplicate standards found for {assignment_name!r}: {duplicates}")

    return AssignmentSpec(
        assignment_name=assignment_name,
        standards=tuple(standards),
        additional_feedback_row=(additional_rows[0] if include_additional_feedback else 0),
    )


EARNED_RE = re.compile(
    r"^\s*(?P<name>[^:]+?)\s*:\s*(?P<earned>\d+(?:\.\d+)?)\s*/\s*"
    r"(?P<possible>\d+(?:\.\d+)?)\s*(?P<note>.*)\s*$"
)
DEDUCTION_RE = re.compile(
    r"^\s*(?P<name>[^:]+?)\s*:\s*-(?P<deduction>\d+(?:\.\d+)?)\s*(?P<note>.*)\s*$"
)
SPECIAL_RE = re.compile(
    r"^\s*(?P<kind>Complete|Blank|Missing|Additional)\s*:\s*(?P<note>.*)\s*$",
    re.I,
)
STANDARD_NOTE_RE = re.compile(r"^\s*(?P<name>[^:]+?)\s*:\s*(?P<note>.+?)\s*$")


def format_points(value: float) -> str:
    """Format a score compactly while retaining the tutorial's decimal place."""
    text = f"{value:.10f}".rstrip("0").rstrip(".")
    return text if "." in text else text + ".0"




def parse_grading_comments(
    comments: Sequence[CommentRecord],
    spec: AssignmentSpec,
    *,
    ignored_standard_names: Sequence[str] = (),
) -> tuple[
    str,
    tuple[CellUpdate, ...],
    str,
    tuple[str, ...],
    tuple[tuple[str, int], ...],
]:
    """Combine criterion-tagged PR comments into one grading result.

    ``Mapping: 0.8/1.0 Fix the projection.`` sets the score and the Sheet note.
    ``Mapping: Explain the legend.`` (no score) adds a note, full credit.
    Latest score per criterion wins; all notes are kept. Untagged comments
    are skipped.
    """
    standards_by_key = {canonical_name(item.name): item for item in spec.standards}
    ignored_standard_keys = {canonical_name(name) for name in ignored_standard_names}
    ordered = sorted(comments, key=lambda item: (item.timestamp, item.comment_id))
    scores: dict[str, tuple[float, CommentRecord]] = {}
    criterion_lines: dict[str, list[tuple[CommentRecord, str]]] = {
        key: [] for key in standards_by_key
    }
    additional_parts: list[str] = []
    special_events: list[tuple[CommentRecord, str, str, str]] = []
    warnings: list[str] = []
    criterion_used: set[tuple[str, int]] = set()
    additional_used: set[tuple[str, int]] = set()

    def comment_key(comment: CommentRecord) -> tuple[str, int]:
        return comment.source, comment.comment_id

    for comment in ordered:
        for line_number, line in enumerate(comment.body.splitlines(), start=1):
            special_match = SPECIAL_RE.match(line)
            if special_match:
                kind = special_match.group("kind").casefold()
                note = special_match.group("note").strip()
                if kind == "additional":
                    if note and spec.additional_feedback_row > 0:
                        additional_parts.append(note)
                        additional_used.add(comment_key(comment))
                    continue
                special_events.append((comment, kind, note, line.strip()))
                continue

            earned_match = EARNED_RE.match(line)
            deduction_match = DEDUCTION_RE.match(line)
            if earned_match or deduction_match:
                match = earned_match or deduction_match
                assert match is not None
                supplied_name = match.group("name").strip()
                key = canonical_name(supplied_name)
                entry = standards_by_key.get(key)
                if entry is None:
                    if key in ignored_standard_keys:
                        continue
                    raise SyncError(
                        f"Comment {comment.url}, line {line_number}: unknown standard "
                        f"{supplied_name!r} for {spec.assignment_name}."
                    )
                if supplied_name != entry.name:
                    warnings.append(
                        f"Comment {comment.url}, line {line_number}: normalized "
                        f"{supplied_name!r} to Gradebook Reference name {entry.name!r}."
                    )
                if earned_match:
                    earned = float(earned_match.group("earned"))
                    stated_possible = float(earned_match.group("possible"))
                    note = earned_match.group("note").strip()
                    if abs(stated_possible - entry.points_possible) > POINT_TOLERANCE:
                        raise SyncError(
                            f"Comment {comment.url}, {entry.name}: stated total "
                            f"{stated_possible:g} does not match Gradebook Reference "
                            f"{entry.points_possible:g}."
                        )
                else:
                    deduction = float(deduction_match.group("deduction"))
                    earned = entry.points_possible - deduction
                    note = deduction_match.group("note").strip()
                if earned < -POINT_TOLERANCE or earned > entry.points_possible + POINT_TOLERANCE:
                    raise SyncError(
                        f"Comment {comment.url}, {entry.name}: earned points {earned:g} "
                        f"are outside 0 to {entry.points_possible:g}."
                    )
                previous = scores.get(key)
                earned = max(0.0, min(entry.points_possible, earned))
                if previous is not None and abs(previous[0] - earned) > POINT_TOLERANCE:
                    warnings.append(
                        f"{entry.name} has more than one score; the latest score "
                        f"{format_points(earned)}/{format_points(entry.points_possible)} is used."
                    )
                scores[key] = (earned, comment)
                criterion_lines[key].append((comment, line.strip()))
                criterion_used.add(comment_key(comment))
                continue

            note_match = STANDARD_NOTE_RE.match(line)
            if note_match:
                key = canonical_name(note_match.group("name"))
                if key in ignored_standard_keys:
                    continue
                if key in standards_by_key:
                    criterion_lines[key].append((comment, line.strip()))
                    criterion_used.add(comment_key(comment))

    latest_criterion_comment = max(
        (
            source
            for criterion_feedback in criterion_lines.values()
            for source, _ in criterion_feedback
        ),
        key=lambda item: (item.timestamp, item.comment_id),
        default=None,
    )
    latest_special = max(
        special_events,
        key=lambda item: (item[0].timestamp, item[0].comment_id),
        default=None,
    )
    special_is_latest = latest_special is not None and (
        latest_criterion_comment is None
        or (latest_special[0].timestamp, latest_special[0].comment_id)
        > (latest_criterion_comment.timestamp, latest_criterion_comment.comment_id)
    )

    def exact_criterion_lines(key: str) -> list[str]:
        sheet_lines: list[str] = []
        seen_lines: set[tuple[str, int, str]] = set()
        for source, raw_line in criterion_lines[key]:
            dedupe_key = (source.source, source.comment_id, raw_line)
            if dedupe_key in seen_lines:
                continue
            seen_lines.add(dedupe_key)
            sheet_lines.append(raw_line)
        return sheet_lines

    if special_is_latest:
        special_comment, kind, note, raw_special_line = latest_special
        if kind == "complete":
            if scores:
                warnings.append(
                    "The later Complete: comment overrides earlier criterion scores; "
                    "criterion comments are retained."
                )
            updates = tuple(
                CellUpdate(
                    item.row,
                    item.points_possible,
                    "\n".join(exact_criterion_lines(canonical_name(item.name))),
                )
                for item in spec.standards
            )
            additional = raw_special_line
            active_used = criterion_used | {comment_key(special_comment)}
            return kind, updates, additional, tuple(warnings), tuple(sorted(active_used))
        elif kind == "blank":
            earlier_criterion_feedback = bool(scores) or any(criterion_lines.values())
            if earlier_criterion_feedback:
                warnings.append(
                    f"The later {kind.title()}: comment overrides earlier criterion feedback."
                )
            updates = tuple(CellUpdate(item.row, 0.0, "") for item in spec.standards)
            additional = raw_special_line
        else:
            earlier_criterion_feedback = bool(scores) or any(criterion_lines.values())
            if earlier_criterion_feedback:
                warnings.append(
                    "The later Missing: comment leaves the assignment ungraded and "
                    "overrides earlier criterion feedback."
                )
            updates = ()
            additional = raw_special_line
        if additional_parts:
            additional += "\n" + "\n".join(additional_parts)
        active_used = additional_used | {comment_key(special_comment)}
        return kind, updates, additional, tuple(warnings), tuple(sorted(active_used))

    if not scores and not any(criterion_lines.values()):
        raise SyncError("No criterion-tagged GitHub comment from an allowed grader was found.")

    updates_list: list[CellUpdate] = []
    comment_summaries: list[str] = []
    for entry in spec.standards:
        key = canonical_name(entry.name)
        score = scores.get(key)
        raw_criterion_lines = criterion_lines[key]
        if score is None:
            points = entry.points_possible
            if not raw_criterion_lines:
                updates_list.append(CellUpdate(entry.row, points, ""))
                continue
        else:
            points, _ = score
        sheet_lines = exact_criterion_lines(key)
        sheet_note = "\n".join(sheet_lines)
        updates_list.append(CellUpdate(entry.row, points, sheet_note))
        comment_summaries.extend(sheet_lines)

    if spec.additional_feedback_row > 0:
        automatic_additional = "; ".join(comment_summaries)
        additional_sections = [automatic_additional, *additional_parts]
        additional_feedback = "\n".join(
            section for section in additional_sections if section.strip()
        )
    else:
        additional_feedback = ""

    return (
        "standards",
        tuple(updates_list),
        additional_feedback,
        tuple(warnings),
        tuple(sorted(criterion_used | additional_used)),
    )


class GitHubAPI:
    def __init__(self, token: str, api_url: str = DEFAULT_API):
        if not token:
            raise SyncError("GITHUB_TOKEN is not set.")
        self.token = token
        self.api_url = api_url.rstrip("/")

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        url = self.api_url + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        request = urllib.request.Request(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self.token}",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "sds192-classroom50-gradebook-sync",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            raise SyncError(f"GitHub API returned HTTP {exc.code} for {path}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise SyncError(f"Could not reach GitHub API for {path}: {exc.reason}") from exc

    def paged(self, path: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        base = dict(params or {})
        base["per_page"] = 100
        output: list[dict[str, Any]] = []
        for page in range(1, 101):
            base["page"] = page
            chunk = self.get(path, base)
            if not isinstance(chunk, list):
                raise SyncError(f"Expected a list from GitHub API path {path}.")
            output.extend(chunk)
            if len(chunk) < 100:
                return output
        raise SyncError(f"GitHub pagination exceeded 10,000 records for {path}.")

    def current_login(self) -> str:
        return str(self.get("/user").get("login", ""))

    def feedback_pr(self, organization: str, repository: str, title: str) -> int | None:
        pulls = self.paged(f"/repos/{organization}/{repository}/pulls", {"state": "all"})
        matches = [pull for pull in pulls if str(pull.get("title", "")).casefold() == title.casefold()]
        if not matches:
            return None
        matches.sort(key=lambda pull: (pull.get("state") == "open", pull.get("updated_at", "")), reverse=True)
        return int(matches[0]["number"])

    def comments(self, organization: str, repository: str, pull_number: int) -> list[CommentRecord]:
        paths = [
            ("review_comment", f"/repos/{organization}/{repository}/pulls/{pull_number}/comments"),
            ("conversation_comment", f"/repos/{organization}/{repository}/issues/{pull_number}/comments"),
            ("review", f"/repos/{organization}/{repository}/pulls/{pull_number}/reviews"),
        ]
        records: list[CommentRecord] = []
        for source, path in paths:
            for item in self.paged(path):
                body = str(item.get("body") or "")
                if not body.strip():
                    continue
                user = item.get("user") or {}
                records.append(
                    CommentRecord(
                        source=source,
                        comment_id=int(item.get("id", 0)),
                        author=str(user.get("login") or ""),
                        body=body,
                        url=str(item.get("html_url") or ""),
                        created_at=str(item.get("submitted_at") or item.get("created_at") or ""),
                        updated_at=str(item.get("updated_at") or item.get("submitted_at") or ""),
                        path=str(item.get("path") or ""),
                        line=(
                            int(item.get("line") or item.get("original_line"))
                            if item.get("line") or item.get("original_line")
                            else None
                        ),
                    )
                )
        return records


def load_config(path: str) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as handle:
            config = json.load(handle)
    except FileNotFoundError as exc:
        raise SyncError(f"Config file not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise SyncError(f"Invalid JSON in {path}: {exc}") from exc
    required = ["organization", "classroom_slug", "allowed_grader_logins"]
    missing = [key for key in required if not config.get(key)]
    if missing:
        raise SyncError(f"Missing config fields: {', '.join(missing)}")
    return config


def assignment_slug(config: dict[str, Any], assignment_name: str) -> str:
    configured = config.get("assignment_slugs") or {}
    if assignment_name in configured:
        return str(configured[assignment_name]).strip().casefold()
    target = canonical_name(assignment_name)
    for configured_name, configured_slug in configured.items():
        if canonical_name(configured_name) == target:
            return str(configured_slug).strip().casefold()
    return slugify(assignment_name)
