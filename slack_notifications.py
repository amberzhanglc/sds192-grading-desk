"""Build Slack feedback messages from the gradebook and send them."""

from __future__ import annotations

import json
import re
import unicodedata
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

from manual_grading import GID_RE, GradeSnapshot, StudentRecord
from sync_grades import AssignmentSpec, SyncError, canonical_name, numeric


SLACK_ID_RE = re.compile(r"^[UW][A-Z0-9]+$")
HYPERLINK_RE = re.compile(r"HYPERLINK\(\s*\"([^\"]+)\"", re.IGNORECASE)
PLAIN_URL_RE = re.compile(r"https?://[^\s\"')]+", re.IGNORECASE)
MISSING_FEEDBACK_RE = re.compile(r"^\s*Missing\s*:", re.IGNORECASE)


@dataclass(frozen=True)
class GradebookContact:
    username: str
    worksheet: str | None
    display_name: str
    slack_id: str
    gradebook_link: str
    gradelog_row: int | None


@dataclass(frozen=True)
class SlackDraft:
    username: str
    worksheet: str
    display_name: str
    slack_id: str
    gradebook_link: str
    assignment_name: str
    message: str
    snapshot: GradeSnapshot
    staff_test_copy: bool = False


@dataclass(frozen=True)
class SlackSendResult:
    username: str
    slack_id: str
    ok: bool
    detail: str


def normalized_person_name(value: Any) -> str:
    decomposed = unicodedata.normalize("NFKD", str(value or "").casefold())
    return "".join(character for character in decomposed if character.isalnum())


def extract_gradebook_link(value: Any) -> str:
    """Extract a URL from either a pasted link or a HYPERLINK formula."""
    text = str(value or "").strip()
    if not text:
        return ""
    formula_match = HYPERLINK_RE.search(text)
    if formula_match:
        return formula_match.group(1).replace('""', '"').strip()
    url_match = PLAIN_URL_RE.search(text)
    return url_match.group(0).strip() if url_match else ""


def build_gradebook_contacts(
    students: Sequence[StudentRecord],
    gradelog_rows: Sequence[Sequence[Any]],
    worksheet_titles_by_gid: Mapping[str, str],
) -> list[GradebookContact]:
    """Match Class Gradelog rows to student worksheets (by gid link, else by name)."""
    students_by_sheet = {
        str(student.worksheet or "").casefold(): student
        for student in students
        if student.worksheet
    }
    students_by_name: dict[str, list[StudentRecord]] = {}
    for student in students:
        key = normalized_person_name(student.display_name)
        if key:
            students_by_name.setdefault(key, []).append(student)

    matched: dict[str, GradebookContact] = {}
    for row_number, raw_row in enumerate(gradelog_rows, start=1):
        row = list(raw_row) + [""] * max(0, 3 - len(raw_row))
        display_name = str(row[0] or "").strip()
        gradebook_link = extract_gradebook_link(row[1])
        slack_id = str(row[2] or "").strip().upper()

        student: StudentRecord | None = None
        gid_match = GID_RE.search(gradebook_link)
        if gid_match:
            worksheet = worksheet_titles_by_gid.get(gid_match.group(1))
            if worksheet:
                student = students_by_sheet.get(worksheet.casefold())

        if student is None and display_name:
            name_matches = students_by_name.get(normalized_person_name(display_name), [])
            if len(name_matches) == 1:
                student = name_matches[0]

        if student is None:
            continue

        matched[student.username.casefold()] = GradebookContact(
            username=student.username,
            worksheet=student.worksheet,
            display_name=display_name or student.display_name or student.username,
            slack_id=slack_id,
            gradebook_link=gradebook_link,
            gradelog_row=row_number,
        )

    output: list[GradebookContact] = []
    for student in students:
        output.append(
            matched.get(
                student.username.casefold(),
                GradebookContact(
                    username=student.username,
                    worksheet=student.worksheet,
                    display_name=student.display_name or student.username,
                    slack_id="",
                    gradebook_link="",
                    gradelog_row=None,
                ),
            )
        )
    return output


def _clean_feedback(value: Any) -> str:
    text = str(value or "").replace("\u200b", "").strip()
    if text in {"#ERROR!", "#REF!"}:
        return "--"
    return text


def _validate_contact(contact: GradebookContact) -> None:
    if not contact.worksheet:
        raise SyncError("Student worksheet is missing.")
    if not SLACK_ID_RE.fullmatch(contact.slack_id):
        raise SyncError("Slack ID is missing or invalid.")
    if not re.match(r"^https?://", contact.gradebook_link, re.IGNORECASE):
        raise SyncError("Published gradebook link is missing.")


def build_slack_draft(
    contact: GradebookContact,
    spec: AssignmentSpec,
    snapshot: GradeSnapshot,
    *,
    staff_test_copy: bool = False,
) -> SlackDraft:
    _validate_contact(contact)
    if len(snapshot.cells) != len(spec.standards):
        raise SyncError("The gradebook rows do not match the assignment standards.")

    if staff_test_copy:
        name = contact.display_name or contact.username
        message = (
            f"Hello {name}! Here is your feedback for your recent assignment: "
            f"{spec.assignment_name}\n\n"
            "*Comments on standards:*\n\t--\n\n"
            "*Additional Feedback:*\n"
            "> Complete: You have received full credit for this lab.\n\n"
            f"Remember, you can check your grades here: {contact.gradebook_link}\n\n"
            "If you have any questions, please reach out to Prof. Cao on Slack! Remember: "
            "If you have no comments on any standards and no Additional Feedback signifying "
            "that your assignment was missing, that means your assignment was done correctly, "
            "has been graded, and no further action needs to be taken. A line with \"--\" can "
            "also be ignored. Thank you."
        )
        return SlackDraft(
            username=contact.username,
            worksheet=contact.worksheet or "",
            display_name=name,
            slack_id=contact.slack_id,
            gradebook_link=contact.gradebook_link,
            assignment_name=spec.assignment_name,
            message=message,
            snapshot=snapshot,
            staff_test_copy=True,
        )

    additional = _clean_feedback(snapshot.additional_feedback)
    missing_assignment = bool(MISSING_FEEDBACK_RE.match(additional))
    comment_lines: list[str] = []
    for standard, cell in zip(spec.standards, snapshot.cells):
        if cell.row != standard.row:
            raise SyncError("The gradebook rows do not match the assignment standards.")
        score = numeric(cell.points)
        if score is None:
            if missing_assignment:
                continue
            raise SyncError(f"{standard.name}: score has not been entered.")
        if score < 0 or score > standard.points_possible:
            raise SyncError(f"{standard.name}: score is outside the allowed range.")
        note = _clean_feedback(cell.note)
        if note:
            if canonical_name(note).startswith(canonical_name(standard.name)):
                comment_lines.append(f"\t{note}")
            else:
                comment_lines.append(f"\t{standard.name}: {note}")

    comments = "\n".join(comment_lines) if comment_lines else "\t--"
    additional = additional or "--"
    name = contact.display_name or contact.username
    if missing_assignment:
        opening = (
            f"Hello {name}! There is an issue to resolve before your recent assignment "
            f"can be graded: {spec.assignment_name}"
        )
    else:
        opening = (
            f"Hello {name}! Here is your feedback for your recent assignment: "
            f"{spec.assignment_name}"
        )
    message = (
        f"{opening}\n\n"
        f"*Comments on standards:*\n{comments}\n\n"
        f"*Additional Feedback:*\n> {additional}\n\n"
        f"Remember, you can check your grades here: {contact.gradebook_link}\n\n"
        "If you have any questions, please reach out to Prof. Cao on Slack! Remember: "
        "If you have no comments on any standards and no Additional Feedback signifying "
        "that your assignment was missing, that means your assignment was done correctly, "
        "has been graded, and no further action needs to be taken. A line with \"--\" can "
        "also be ignored. Thank you."
    )
    return SlackDraft(
        username=contact.username,
        worksheet=contact.worksheet or "",
        display_name=name,
        slack_id=contact.slack_id,
        gradebook_link=contact.gradebook_link,
        assignment_name=spec.assignment_name,
        message=message,
        snapshot=snapshot,
    )


def slack_preview_rows(drafts: Sequence[SlackDraft]) -> list[dict[str, str]]:
    return [
        {
            "Student": draft.display_name,
            "Username": draft.username,
            "Slack ID": draft.slack_id,
            "Assignment": draft.assignment_name,
        }
        for draft in drafts
    ]


class SlackWebAPI:
    """Small Slack Web API client using a bot token."""

    def __init__(
        self,
        token: str,
        opener: Callable[..., Any] | None = None,
        api_base: str = "https://slack.com/api",
    ):
        cleaned = str(token or "").strip()
        if not cleaned.startswith("xoxb-"):
            raise SyncError("Enter the bot token that begins with xoxb-.")
        self.token = cleaned
        self.opener = opener or urllib.request.urlopen
        self.api_base = api_base.rstrip("/")

    def _post(self, method: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        request = urllib.request.Request(
            f"{self.api_base}/{method}",
            data=json.dumps(dict(payload)).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json; charset=utf-8",
            },
            method="POST",
        )
        try:
            with self.opener(request, timeout=20) as response:
                body = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            raise SyncError(f"Slack returned HTTP {exc.code}.") from exc
        except urllib.error.URLError as exc:
            raise SyncError(f"Could not reach Slack: {exc.reason}") from exc
        except TimeoutError as exc:
            raise SyncError("Slack request timed out.") from exc
        try:
            result = json.loads(body)
        except json.JSONDecodeError as exc:
            raise SyncError("Slack returned an unreadable response.") from exc
        if not result.get("ok"):
            raise SyncError(f"Slack rejected the request: {result.get('error', 'unknown_error')}")
        return result

    def test_auth(self) -> str:
        result = self._post("auth.test", {})
        return str(result.get("user") or result.get("team") or "Slack app")

    def send(self, draft: SlackDraft) -> SlackSendResult:
        try:
            conversation = self._post(
                "conversations.open",
                {"users": draft.slack_id},
            )
            channel = str((conversation.get("channel") or {}).get("id") or "")
            if not channel:
                raise SyncError("Slack did not return a direct-message channel.")
            result = self._post(
                "chat.postMessage",
                {"channel": channel, "text": draft.message, "unfurl_links": False},
            )
            detail = str(result.get("ts") or result.get("channel") or "sent")
            return SlackSendResult(draft.username, draft.slack_id, True, detail)
        except SyncError as exc:
            return SlackSendResult(draft.username, draft.slack_id, False, str(exc))
