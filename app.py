"""Local Streamlit interface for grading SDS192 assignments."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import streamlit as st

from local_profile import (
    LocalProfileError,
    forget_github_token,
    forget_slack_token,
    load_github_token,
    load_google_credentials,
    load_semester_profile,
    load_slack_token,
    remember_semester,
    save_github_token,
    save_slack_token,
)
from manual_grading import (
    ClassroomRosterEntry,
    ClassroomTeam,
    GoogleGradebookSession,
    ManualGradePlan,
    StudentRecord,
    assignment_classroom_mode,
    assignment_is_classroom_ready,
    build_manual_plan,
    build_miscellaneous_spec,
    build_quick_score_plan,
    discover_gradebook_students_from_roster,
    discover_students_from_roster,
    download_public_classroom50_file,
    list_assignment_names,
    list_miscellaneous_items,
    merge_classroom50_slugs,
    parse_classroom50_assignments,
    parse_classroom50_assignment_slugs,
    parse_classroom50_roster,
    parse_classroom50_teams,
    preview_rows,
    resolve_classroom50_team_names,
    snapshots_equal,
)

from slack_notifications import (
    SlackDraft,
    SlackWebAPI,
    build_gradebook_contacts,
    build_slack_draft,
    slack_preview_rows,
)

from github_grading import (
    GroupGitHubResult,
    GitHubImportResult,
    evidence_rows as github_evidence_rows,
    import_status_rows,
    prepare_group_github_import,
    prepare_github_imports,
)
from sync_grades import (
    GitHubAPI,
    SyncError,
    assignment_slug,
    build_assignment_spec,
    canonical_name,
    load_config,
)


APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "config.json"


st.set_page_config(page_title="SDS192 Grading Desk", page_icon="✓", layout="wide")
st.markdown(
    """
    <style>
      :root { --ink:#17243a; --muted:#5f6b7a; --line:#dce3ec; --brand:#1d4ed8; }
      .stApp { background: #f6f8fb; color: var(--ink); }
      .block-container { max-width: 1240px; padding-top: 2.2rem; padding-bottom: 4rem; }
      h1, h2, h3 { color: var(--ink); letter-spacing: -0.025em; }
      [data-testid="stMetric"] { background:white; border:1px solid var(--line); border-radius:12px; padding:14px; }
      [data-testid="stForm"], [data-testid="stExpander"] { background:white; border-color:var(--line); }
      code { color:#17376b; }
    </style>
    """,
    unsafe_allow_html=True,
)


def base_config() -> dict[str, Any]:
    try:
        return load_config(str(CONFIG_PATH))
    except SyncError:
        return {
            "organization": "",
            "classroom_slug": "",
            "spreadsheet_id": "",
            "reference_worksheet": "Gradebook Reference",
            "assignment_slugs": {},
        }


def secret_fingerprint(credentials: dict[str, Any], settings: dict[str, Any]) -> str:
    payload = {
        "private_key_id": credentials.get("private_key_id"),
        "client_email": credentials.get("client_email"),
        "organization": settings.get("organization"),
        "classroom_slug": settings.get("classroom_slug"),
        "spreadsheet": settings.get("spreadsheet_id"),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def clear_preview() -> None:
    st.session_state.pop("grade_preview", None)
    st.session_state.pop("preview_spec", None)


def clear_slack_preview() -> None:
    st.session_state.pop("slack_preview", None)
    st.session_state.pop("slack_confirmation_checkbox", None)


def clear_github_import() -> None:
    st.session_state.pop("github_import_context", None)
    st.session_state.pop("group_github_context", None)


def student_label(student: StudentRecord) -> str:
    return student.label


def load_live_students(
    gradebook: GoogleGradebookSession,
    config: dict[str, Any],
    assignment: str,
    roster: list[ClassroomRosterEntry],
    include_teaching_staff: bool,
) -> list[StudentRecord]:
    titles = gradebook.worksheet_title_map()
    names = gradebook.student_display_names(str(config.get("gradelog_worksheet") or "Class Gradelog Template"))
    return discover_students_from_roster(
        roster,
        config,
        assignment,
        titles,
        names,
        include_teaching_staff=include_teaching_staff,
    )


def load_gradebook_students(
    gradebook: GoogleGradebookSession,
    config: dict[str, Any],
    roster: list[ClassroomRosterEntry],
    include_teaching_staff: bool,
) -> list[StudentRecord]:
    """Load active worksheet-backed students without requiring an assignment repo."""
    titles = gradebook.worksheet_title_map()
    names = gradebook.student_display_names(
        str(config.get("gradelog_worksheet") or "Class Gradelog Template")
    )
    return discover_gradebook_students_from_roster(
        roster,
        titles,
        names,
        include_teaching_staff=include_teaching_staff,
    )


def establish_connection(
    settings: dict[str, Any], credentials: dict[str, Any]
) -> dict[str, Any]:
    gradebook = GoogleGradebookSession(credentials, settings["spreadsheet_id"])
    reference = str(settings.get("reference_worksheet") or "Gradebook Reference")
    reference_rows = gradebook.reference_rows(reference)
    assignments = list_assignment_names(reference_rows)
    quick_score_items = list_miscellaneous_items(reference_rows)
    if not assignments and not quick_score_items:
        raise SyncError("No assignments were found in Gradebook Reference columns D/E.")

    raw_assignments = download_public_classroom50_file(settings, "assignments.json")
    manifest_slugs = parse_classroom50_assignment_slugs(raw_assignments)
    classroom_assignments = parse_classroom50_assignments(raw_assignments)
    roster = parse_classroom50_roster(
        download_public_classroom50_file(settings, "roster.csv")
    )
    team_data_error = ""
    try:
        raw_teams = download_public_classroom50_file(settings, "teams.json")
        raw_scores = download_public_classroom50_file(settings, "scores.json")
    except SyncError as exc:
        raw_teams = json.dumps({"assignments": {}})
        raw_scores = json.dumps({"assignments": {}})
        team_data_error = str(exc)
    settings = merge_classroom50_slugs(settings, assignments, manifest_slugs)
    return {
        "fingerprint": secret_fingerprint(credentials, settings),
        "gradebook": gradebook,
        "config": settings,
        "reference_rows": reference_rows,
        "assignments": assignments,
        "grading_assignments": assignments + quick_score_items,
        "quick_score_items": quick_score_items,
        "roster": roster,
        "classroom_assignments": manifest_slugs,
        "classroom_assignments_by_slug": classroom_assignments,
        "classroom_teams_json": raw_teams,
        "classroom_scores_json": raw_scores,
        "team_data_error": team_data_error,
        "manifest_loaded": True,
        "client_email": str(credentials.get("client_email") or ""),
        "credentials_for_saving": credentials,
    }


def render_connection_panel(config: dict[str, Any]) -> None:
    st.sidebar.header("Semester setup")
    saved_profile: dict[str, str] | None = None
    try:
        saved_profile = load_semester_profile()
        if saved_profile:
            config.update(saved_profile)
    except LocalProfileError as exc:
        st.sidebar.warning(str(exc))

    connection = st.session_state.get("connection")
    if connection and not connection.get("credentials_for_saving"):
        uploaded = st.session_state.get("google_key_input")
        if uploaded is not None:
            try:
                connection["credentials_for_saving"] = json.loads(uploaded.getvalue())
            except (json.JSONDecodeError, UnicodeDecodeError):
                pass

    if (
        connection is None
        and saved_profile
        and not st.session_state.get("connection_editing")
        and not st.session_state.get("saved_connection_checked")
    ):
        st.session_state["saved_connection_checked"] = True
        try:
            credentials = load_google_credentials()
            if credentials is None:
                raise LocalProfileError("The saved Google key was not found on this Mac.")
            connection = establish_connection(dict(config), credentials)
            st.session_state["connection"] = connection
        except (LocalProfileError, SyncError) as exc:
            st.session_state["connection_editing"] = True
            st.sidebar.warning(str(exc))
        except Exception as exc:
            st.session_state["connection_editing"] = True
            st.sidebar.warning(f"Could not open the saved semester: {exc}")

    editing = bool(st.session_state.get("connection_editing"))
    connection = st.session_state.get("connection")
    if connection and not editing:
        st.sidebar.success(connection["gradebook"].title)
        if saved_profile:
            st.sidebar.caption("This semester is saved on this Mac.")
        else:
            credentials = connection.get("credentials_for_saving")
            if st.sidebar.button(
                "Remember this semester on this Mac", width="stretch"
            ):
                try:
                    if not credentials:
                        raise LocalProfileError(
                            "Choose Change semester and upload the Google JSON key once more."
                        )
                    remember_semester(connection["config"], credentials)
                    st.sidebar.success("Semester saved.")
                    st.rerun()
                except LocalProfileError as exc:
                    st.sidebar.error(str(exc))
        if st.sidebar.button("Change semester", width="stretch"):
            st.session_state["connection_editing"] = True
            clear_preview()
            clear_slack_preview()
            clear_github_import()
            st.rerun()
        return

    if connection and editing and st.sidebar.button("Cancel changes", width="stretch"):
        st.session_state["connection_editing"] = False
        st.rerun()

    organization = st.sidebar.text_input(
        "GitHub organization",
        value=str(config.get("organization") or ""),
        key="organization_input",
    )
    classroom_slug = st.sidebar.text_input(
        "Classroom slug",
        value=str(config.get("classroom_slug") or ""),
        key="classroom_slug_input",
    )
    spreadsheet = st.sidebar.text_input(
        "Google Sheet URL or ID",
        value=str(config.get("spreadsheet_id") or ""),
        key="spreadsheet_input",
        help="Full URL or just the ID.",
    )
    key_file = st.sidebar.file_uploader(
        "Google service-account JSON key",
        type=["json"],
        help="Leave blank to keep the saved key.",
        key="google_key_input",
    )
    remember = st.sidebar.checkbox(
        "Remember this semester on this Mac",
        value=True,
    )
    settings = dict(config)
    settings.update(
        {
            "organization": organization.strip(),
            "classroom_slug": classroom_slug.strip(),
            "spreadsheet_id": spreadsheet.strip(),
        }
    )

    if st.sidebar.button("Connect", type="primary", width="stretch"):
        clear_preview()
        try:
            if key_file is not None:
                try:
                    credentials = json.loads(key_file.getvalue())
                except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                    raise SyncError(f"The uploaded Google key is not valid JSON: {exc}") from exc
            else:
                try:
                    credentials = load_google_credentials()
                except LocalProfileError as exc:
                    raise SyncError(str(exc)) from exc
                if credentials is None:
                    raise SyncError("Please upload the Google service-account JSON file.")

            new_connection = establish_connection(settings, credentials)
            st.session_state["connection"] = new_connection
            st.session_state.pop("students_context", None)
            st.session_state.pop("slack_context", None)
            clear_github_import()
            st.session_state["connection_editing"] = False
            st.session_state["saved_connection_checked"] = True
            saved_ok = True
            if remember:
                try:
                    remember_semester(new_connection["config"], credentials)
                except LocalProfileError as exc:
                    saved_ok = False
                    st.sidebar.warning(
                        "Connected, but this semester could not be saved: " + str(exc)
                    )
            st.sidebar.success("Gradebook connected.")
            if saved_ok:
                st.rerun()
        except SyncError as exc:
            st.sidebar.error(str(exc))
        except Exception as exc:
            st.sidebar.error(f"Connection check failed: {exc}")

def render_preview(connection: dict[str, Any]) -> None:
    plans: list[ManualGradePlan] | None = st.session_state.get("grade_preview")
    spec = st.session_state.get("preview_spec")
    if not plans or spec is None:
        return

    st.divider()
    st.subheader("Preview exact cell changes")
    st.dataframe(preview_rows(plans, spec), width="stretch", hide_index=True)
    st.caption(f"{len(plans)} student(s)")
    understand = st.checkbox(
        "Looks right",
        key="confirmation_checkbox",
    )
    if st.button(
        "Write previewed values to Google Sheet",
        type="primary",
        disabled=not understand,
    ):
        try:
            gradebook: GoogleGradebookSession = connection["gradebook"]
            gradebook.apply_plans(plans)
            st.success(f"Grades saved for {len(plans)} student(s).")
            st.session_state.pop("grade_preview", None)
            st.session_state.pop("preview_spec", None)
            st.session_state.pop("confirmation_checkbox", None)
        except SyncError as exc:
            st.error(str(exc))


def render_github_import(
    connection: dict[str, Any],
    spec,
    ready: list[StudentRecord],
    context_key: str,
) -> None:
    """Read GitHub grading comments and feed them into the normal preview."""
    config = connection["config"]
    st.caption(
        "Comment format: `Criterion: 0.20/0.28 note` (no score = full credit), "
        "`Complete:` for full credit, `Missing:` if the file wasn't submitted."
    )

    saved_token: str | None = None
    try:
        saved_token = load_github_token(config)
    except LocalProfileError as exc:
        st.warning(str(exc))
    if saved_token:
        st.session_state.setdefault("github_token_input", saved_token)
        token_status, token_action = st.columns([4, 1])
        token_status.caption("A GitHub token is saved for this semester on this Mac.")
        if token_action.button("Forget GitHub token", width="stretch"):
            forget_github_token()
            st.session_state.pop("github_token_input", None)
            st.session_state.pop("remember_github_token_checkbox", None)
            clear_github_import()
            st.rerun()

    selected = st.multiselect(
        "Students whose GitHub grading comments should be read",
        ready,
        format_func=student_label,
        key=f"github_students:{context_key}",
    )
    token = st.text_input(
        "GitHub access token",
        type="password",
        placeholder="ghp_... or github_pat_...",
        key="github_token_input",
        help="Needs read access to the course org's repos. Read-only.",
    )
    remember_token = st.checkbox(
        "Remember this GitHub token on this Mac for this semester",
        value=True,
        key="remember_github_token_checkbox",
    )
    if st.button("Read GitHub grading comments", type="primary"):
        clear_preview()
        clear_github_import()
        try:
            if not selected:
                raise SyncError("Select at least one student.")
            if not token.strip():
                raise SyncError("Enter a GitHub access token.")
            github = GitHubAPI(token.strip())
            login = github.current_login()
            if remember_token:
                save_github_token(config, token)
            else:
                forget_github_token()
            results = prepare_github_imports(
                github,
                connection["gradebook"],
                config,
                spec,
                selected,
            )
            st.session_state["github_import_context"] = {
                "key": context_key,
                "login": login,
                "results": results,
            }
            plans = [result.plan for result in results if result.plan is not None]
            if plans:
                st.session_state["grade_preview"] = plans
                st.session_state["preview_spec"] = spec
        except (LocalProfileError, SyncError) as exc:
            st.error(str(exc))

    import_context = st.session_state.get("github_import_context")
    if not import_context or import_context.get("key") != context_key:
        return
    results: list[GitHubImportResult] = import_context["results"]
    st.caption(f"Authenticated with GitHub as @{import_context['login']}.")
    st.dataframe(
        import_status_rows(results),
        width="stretch",
        hide_index=True,
        column_config={"Summary": st.column_config.LinkColumn("Source comment")},
    )
    failed = [result for result in results if result.plan is None]
    if failed:
        st.warning(
            f"{len(failed)} student(s) skipped (see status above)."
        )
    evidence = github_evidence_rows(results)
    if evidence:
        with st.expander("GitHub comments used for review", expanded=False):
            st.dataframe(
                evidence,
                width="stretch",
                hide_index=True,
                column_config={"Link": st.column_config.LinkColumn("Open on GitHub")},
            )


def assignment_uses_manual_team_scores(config: dict[str, Any], assignment: str) -> bool:
    """Return whether a team repository is evidence rather than a score source."""
    configured = config.get("manual_team_assignments")
    if isinstance(configured, list):
        targets = {canonical_name(item) for item in configured}
        return canonical_name(assignment) in targets
    return "interview" in canonical_name(assignment)


def github_import_excluded_standards(
    config: dict[str, Any], assignment: str
) -> tuple[str, ...]:
    """Return standards whose existing Sheet scores/comments must be preserved."""
    configured = config.get("github_import_excluded_standards")
    if not isinstance(configured, dict):
        return ()
    target = canonical_name(assignment)
    for configured_assignment, names in configured.items():
        if canonical_name(configured_assignment) != target or not isinstance(names, list):
            continue
        return tuple(str(name).strip() for name in names if str(name).strip())
    return ()


def assignment_uses_additional_feedback(config: dict[str, Any], assignment: str) -> bool:
    """Return whether this assignment has a writable Additional Feedback row."""
    configured = config.get("assignments_without_additional_feedback")
    if not isinstance(configured, list):
        return True
    disabled = {canonical_name(item) for item in configured}
    return canonical_name(assignment) not in disabled


def configured_assignment_spec(connection: dict[str, Any], assignment: str):
    """Build the reference mapping while honoring assignment-specific row policy."""
    return build_assignment_spec(
        connection["reference_rows"],
        assignment,
        include_additional_feedback=assignment_uses_additional_feedback(
            connection["config"], assignment
        ),
    )


def _team_members(
    team: ClassroomTeam, students: list[StudentRecord]
) -> tuple[list[StudentRecord], list[str]]:
    by_username = {student.username.casefold(): student for student in students}
    ready: list[StudentRecord] = []
    excluded: list[str] = []
    for username in team.members:
        student = by_username.get(username.casefold())
        if student is not None and student.ready:
            ready.append(student)
        else:
            excluded.append(username)
    return ready, excluded


def _group_evidence_rows(result: GroupGitHubResult) -> list[dict[str, Any]]:
    return [
        {
            "Role": "Used for Sheet" if item.is_grading_summary else "Reference only",
            "Location": item.location,
            "Comment": item.body,
            "Author": item.author,
            "Link": item.url,
        }
        for item in result.evidence
    ]


def _render_group_github_reader(
    connection: dict[str, Any],
    spec,
    team: ClassroomTeam,
    members: list[StudentRecord],
    context_key: str,
    manual_scores: bool,
    excluded_standard_names: tuple[str, ...] = (),
) -> None:
    config = connection["config"]
    saved_token: str | None = None
    try:
        saved_token = load_github_token(config)
    except LocalProfileError as exc:
        st.warning(str(exc))
    if saved_token:
        st.session_state.setdefault("github_token_input", saved_token)
        token_status, token_action = st.columns([4, 1])
        token_status.caption("A GitHub token is saved for this semester on this Mac.")
        if token_action.button("Forget GitHub token", width="stretch", key="forget_group_token"):
            forget_github_token()
            st.session_state.pop("github_token_input", None)
            st.session_state.pop("remember_github_token_checkbox", None)
            clear_github_import()
            st.rerun()

    token = st.text_input(
        "GitHub access token",
        type="password",
        placeholder="ghp_... or github_pat_...",
        key="github_token_input",
        help="Needs read access to the course org's repos. Read-only.",
    )
    remember_token = st.checkbox(
        "Remember this GitHub token on this Mac for this semester",
        value=True,
        key="remember_github_token_checkbox",
    )
    if manual_scores:
        button_label = "Read group GitHub comments as reference"
    elif excluded_standard_names:
        button_label = f"Read GitHub comments for the remaining {spec.assignment_name} standards"
    else:
        button_label = "Read group GitHub grading comments"
    if st.button(button_label, type="primary", key=f"read_group:{context_key}:{team.team_slug}"):
        clear_preview()
        st.session_state.pop("group_github_context", None)
        try:
            if not token.strip():
                raise SyncError("Enter a GitHub access token.")
            github = GitHubAPI(token.strip())
            login = github.current_login()
            if remember_token:
                save_github_token(config, token)
            else:
                forget_github_token()
            result = prepare_group_github_import(
                github,
                connection["gradebook"],
                config,
                spec,
                team,
                members,
                manual_scores=manual_scores,
                excluded_standard_names=excluded_standard_names,
            )
            st.session_state["group_github_context"] = {
                "key": f"{context_key}:{team.team_slug}",
                "login": login,
                "result": result,
            }
            if result.plans:
                st.session_state["grade_preview"] = list(result.plans)
                st.session_state["preview_spec"] = spec
        except (LocalProfileError, SyncError) as exc:
            st.error(str(exc))

    github_context = st.session_state.get("group_github_context")
    expected_key = f"{context_key}:{team.team_slug}"
    if not github_context or github_context.get("key") != expected_key:
        return
    result: GroupGitHubResult = github_context["result"]
    st.caption(f"Authenticated with GitHub as @{github_context['login']}.")
    status_row = {
        "Classroom 50 group": result.team.name,
        "Actual repository": result.team.repository,
        "Feedback PR": result.pull_request,
        "Mode": result.grading_mode or (
            "manual per student"
            if manual_scores
            else "selective GitHub import"
            if excluded_standard_names
            else "-"
        ),
        "Status": result.status,
        "Warnings": " ".join(result.warnings),
        "Open": result.pull_request_url,
    }
    st.dataframe(
        [status_row],
        width="stretch",
        hide_index=True,
        column_config={"Open": st.column_config.LinkColumn("Open Feedback PR")},
    )
    evidence = _group_evidence_rows(result)
    if evidence:
        with st.expander("Group GitHub comments", expanded=manual_scores):
            if manual_scores:
                st.caption("Reference only, not written to the Sheet.")
            elif excluded_standard_names:
                st.caption("Comments on hand-graded standards are reference only.")
            st.dataframe(
                evidence,
                width="stretch",
                hide_index=True,
                column_config={"Link": st.column_config.LinkColumn("Open on GitHub")},
            )


def _render_manual_team_form(
    connection: dict[str, Any],
    spec,
    team: ClassroomTeam,
    members: list[StudentRecord],
    context_key: str,
) -> None:
    state_key = f"{context_key}:{team.team_slug}"
    manual_context = st.session_state.get("team_manual_context")
    if st.button(
        "Load current Sheet values for individual scoring",
        key=f"load_team_manual:{state_key}",
    ):
        clear_preview()
        try:
            snapshots = connection["gradebook"].read_snapshots(
                [member.worksheet for member in members if member.worksheet], spec
            )
            st.session_state["team_manual_context"] = {
                "key": state_key,
                "snapshots": snapshots,
            }
            st.rerun()
        except SyncError as exc:
            st.error(str(exc))
    manual_context = st.session_state.get("team_manual_context")
    if not manual_context or manual_context.get("key") != state_key:
        st.info("Load the current Sheet values to score each member.")
        return

    snapshots = manual_context["snapshots"]
    with st.form(f"manual_team_form:{state_key}"):
        form_values: dict[str, dict[str, Any]] = {}
        for member in members:
            snapshot = snapshots[member.worksheet]
            previous_by_row = {cell.row: cell for cell in snapshot.cells}
            with st.expander(member.label, expanded=True):
                values: dict[str, Any] = {"scores": {}, "notes": {}}
                for entry in spec.standards:
                    previous = previous_by_row[entry.row]
                    current_score = previous.points
                    default_score = (
                        float(current_score)
                        if isinstance(current_score, (int, float))
                        else float(entry.points_possible)
                    )
                    score_col, note_col = st.columns([1, 4])
                    values["scores"][entry.row] = score_col.number_input(
                        f"{entry.name} score (max {entry.points_possible:g})",
                        min_value=0.0,
                        max_value=float(entry.points_possible),
                        value=default_score,
                        step=0.01,
                        key=f"team_score:{state_key}:{member.username}:{entry.row}",
                    )
                    values["notes"][entry.row] = note_col.text_area(
                        f"{entry.name} comment (optional)",
                        value=previous.note,
                        key=f"team_note:{state_key}:{member.username}:{entry.row}",
                        height=80,
                    )
                if spec.additional_feedback_row > 0:
                    values["additional"] = st.text_area(
                        "Additional Feedback (optional)",
                        value=snapshot.additional_feedback,
                        key=f"team_additional:{state_key}:{member.username}",
                        height=80,
                    )
                else:
                    values["additional"] = ""
                form_values[member.username.casefold()] = values
        submitted = st.form_submit_button("Preview individual group-member scores", type="primary")
    if submitted:
        clear_preview()
        try:
            plans = []
            for member in members:
                values = form_values[member.username.casefold()]
                plans.append(
                    build_manual_plan(
                        spec,
                        StudentRecord(
                            username=member.username,
                            repository=team.repository,
                            worksheet=member.worksheet,
                            display_name=member.display_name,
                        ),
                        values["scores"],
                        values["notes"],
                        values["additional"],
                        snapshots[member.worksheet],
                    )
                )
            st.session_state["grade_preview"] = plans
            st.session_state["preview_spec"] = spec
        except SyncError as exc:
            st.error(str(exc))


def render_team_grading(
    connection: dict[str, Any],
    spec,
    students: list[StudentRecord],
    assignment: str,
    context_key: str,
) -> None:
    config = connection["config"]
    if connection.get("team_data_error"):
        st.error(
            "Classroom 50 group data could not be loaded. " + connection["team_data_error"]
        )
        return
    source_slug = assignment_slug(config, assignment)
    try:
        teams = parse_classroom50_teams(
            connection["classroom_teams_json"],
            connection["classroom_scores_json"],
            str(config.get("classroom_slug") or ""),
            source_slug,
        )
    except SyncError as exc:
        st.error(str(exc))
        return
    unresolved = [team for team in teams if not team.assigned_name_available]
    name_cache_key = f"resolved_team_names:{connection['fingerprint']}:{source_slug}"
    cached_teams = st.session_state.get(name_cache_key)
    if cached_teams:
        teams = cached_teams
    elif unresolved:
        try:
            saved_token = load_github_token(config)
            if saved_token:
                teams = resolve_classroom50_team_names(
                    GitHubAPI(saved_token),
                    str(config.get("organization") or ""),
                    teams,
                )
                st.session_state[name_cache_key] = teams
        except LocalProfileError:
            pass
    if not teams:
        st.warning(
            "No groups yet for this assignment. Reconnect after students accept it."
        )
        return

    st.subheader("Choose a Classroom 50 group")
    team = st.selectbox(
        "Group",
        teams,
        format_func=lambda item: item.label,
        key=f"team_select:{context_key}",
    )
    members, excluded = _team_members(team, students)
    organization = str(config.get("organization") or "")
    st.markdown(
        f"**Classroom 50 name:** {team.name}  \n"
        f"**Actual repository:** [{team.repository}]"
        f"(https://github.com/{organization}/{team.repository})"
    )
    if not team.assigned_name_available:
        st.warning(
            "Group name not available from Classroom 50 yet."
        )
    if excluded:
        st.warning(
            "Not writable because no active username-named worksheet was found: "
            + ", ".join(excluded)
        )
    if not members:
        st.warning("This group has no active worksheet-backed members to grade.")
        return
    st.caption("Writable group members: " + ", ".join(member.label for member in members))

    excluded_standard_names = github_import_excluded_standards(config, assignment)
    manual_scores = (
        assignment_uses_manual_team_scores(config, assignment)
        and not excluded_standard_names
    )
    if excluded_standard_names:
        st.info("Graded by hand (skipped here): " + ", ".join(excluded_standard_names))
    elif manual_scores:
        st.info("Project + interview: GitHub comments are reference only; score each member below.")
    else:
        st.info("Group grade: the Feedback PR result is copied to every member.")
    _render_group_github_reader(
        connection,
        spec,
        team,
        members,
        context_key,
        manual_scores,
        excluded_standard_names,
    )
    if manual_scores:
        _render_manual_team_form(connection, spec, team, members, context_key)


def render_quick_score_entry(
    connection: dict[str, Any],
    spec,
    ready: list[StudentRecord],
    context_key: str,
) -> None:
    """Everyone gets full credit except the students selected as missing."""
    entry = spec.standards[0]
    st.subheader("Quick score entry")
    st.caption(f"Everyone gets {entry.points_possible:.2f}; selected students get 0.")
    non_submitters = st.multiselect(
        "Students who did not submit",
        ready,
        format_func=student_label,
        key=f"quick_zero_students:{context_key}",
    )
    zero_comment = st.text_area(
        "Comment for zero-score students (optional)",
        key=f"quick_zero_comment:{context_key}",
    )
    if st.button(
        "Preview quick scores",
        type="primary",
        key=f"preview_quick_scores:{context_key}",
    ):
        clear_preview()
        try:
            gradebook: GoogleGradebookSession = connection["gradebook"]
            snapshots = gradebook.read_snapshots(
                [student.worksheet for student in ready if student.worksheet], spec
            )
            zero_usernames = {student.username.casefold() for student in non_submitters}
            plans = []
            for student in ready:
                is_zero = student.username.casefold() in zero_usernames
                plans.append(
                    build_quick_score_plan(
                        spec,
                        student,
                        0 if is_zero else entry.points_possible,
                        zero_comment if is_zero else "",
                        snapshots[student.worksheet],
                    )
                )
            st.session_state["grade_preview"] = plans
            st.session_state["preview_spec"] = spec
        except SyncError as exc:
            st.error(str(exc))


def render_grading_workspace(connection: dict[str, Any]) -> None:
    config = connection["config"]
    col1, col2, col3 = st.columns(3)
    student_count = sum(entry.role == "student" for entry in connection["roster"])
    col1.metric("Classroom 50 roster", f"{student_count} students")
    col2.metric("Google Sheet", connection["gradebook"].title)
    if connection.get("manifest_loaded"):
        configured_count = sum(
            assignment_is_classroom_ready(
                config,
                name,
                connection.get("classroom_assignments", {}),
            )
            for name in connection["assignments"]
        )
        col3.metric("Classroom assignments", f"{configured_count} / {len(connection['assignments'])}")
    else:
        col3.metric("Gradebook assignments", len(connection["assignments"]))

    st.subheader("Choose assignment and students")
    def assignment_label(name: str) -> str:
        if name in connection.get("quick_score_items", []):
            return f"{name} - Quick score entry"
        if not connection.get("manifest_loaded"):
            return name
        ready = assignment_is_classroom_ready(
            config,
            name,
            connection.get("classroom_assignments", {}),
        )
        return f"{name} - {'Classroom ready' if ready else 'not created in Classroom 50'}"

    assignment = st.selectbox(
        "Assignment",
        connection.get("grading_assignments", connection["assignments"]),
        key="assignment_select",
        format_func=assignment_label,
    )
    quick_score_item = assignment in connection.get("quick_score_items", [])
    team_assignment = False
    if quick_score_item:
        spec = build_miscellaneous_spec(connection["reference_rows"], assignment)
        entry = spec.standards[0]
        st.caption(f"Miscellaneous - {entry.points_possible:.2f} point(s) - F{entry.row}:G{entry.row}")
    else:
        spec = configured_assignment_spec(connection, assignment)
        team_assignment = (
            assignment_classroom_mode(
                config,
                assignment,
                connection.get("classroom_assignments_by_slug", {}),
            )
            == "team"
        )
        if spec.additional_feedback_row > 0:
            st.caption(
                f"{len(spec.standards)} standard(s) - Additional Feedback -> G{spec.additional_feedback_row}"
            )
        else:
            st.caption(
                f"{len(spec.standards)} standard(s) - No Additional Assignment Comments row"
            )

    context_key = f"{assignment}:{connection['fingerprint']}"
    include_staff = st.checkbox(
        "Include teaching staff for testing",
        value=False,
    )
    context_key += f":staff={include_staff}"
    assignment_created = quick_score_item or (
        not connection.get("manifest_loaded")
        or assignment_is_classroom_ready(
            config,
            assignment,
            connection.get("classroom_assignments", {}),
        )
    )
    if not assignment_created:
        st.warning(
            "This assignment exists in Gradebook Reference but has not yet been created in Classroom 50."
        )
    if st.button(
        "Load students", type="primary", disabled=not assignment_created
    ):
        clear_preview()
        clear_github_import()
        try:
            if quick_score_item or team_assignment:
                students = load_gradebook_students(
                    connection["gradebook"],
                    config,
                    connection["roster"],
                    include_staff,
                )
            else:
                students = load_live_students(
                    connection["gradebook"],
                    config,
                    assignment,
                    connection["roster"],
                    include_staff,
                )
            st.session_state["students_context"] = {"key": context_key, "students": students}
        except SyncError as exc:
            st.error(str(exc))
    context = st.session_state.get("students_context")
    if not context or context.get("key") != context_key:
        st.info("Choose an assignment, then load students.")
        return
    students: list[StudentRecord] = context["students"]
    if not students:
        st.warning("No students are available for this assignment.")
        return

    ready = [student for student in students if student.ready]
    missing = [student for student in students if not student.ready]
    status_rows = [
        {
            "Student": student.label,
            "Worksheet": student.worksheet or "Missing",
            "Status": "Ready" if student.ready else "Missing worksheet",
        }
        for student in students
    ]
    with st.expander(f"Student readiness - {len(ready)} ready / {len(students)}"):
        st.dataframe(status_rows, width="stretch", hide_index=True)
    if missing:
        st.warning(
            f"{len(missing)} roster member(s) do not yet have a username-named worksheet. "
            "They are excluded from writing."
        )
    if not ready:
        return

    if quick_score_item:
        render_quick_score_entry(connection, spec, ready, context_key)
    elif team_assignment:
        render_team_grading(connection, spec, students, assignment, context_key)
    else:
        render_github_import(connection, spec, ready, context_key)
    render_preview(connection)


def prepare_slack_context(
    connection: dict[str, Any], assignment: str, include_teaching_staff: bool
) -> dict[str, Any]:
    gradebook: GoogleGradebookSession = connection["gradebook"]
    config = connection["config"]
    # Slack uses roster contacts, not repo names (team repos aren't per-student).
    students = load_gradebook_students(
        gradebook,
        config,
        connection["roster"],
        include_teaching_staff,
    )
    gradelog_name = str(config.get("gradelog_worksheet") or "Class Gradelog Template")
    rows, worksheet_titles_by_gid = gradebook.gradelog_contact_source(gradelog_name)
    contacts = build_gradebook_contacts(students, rows, worksheet_titles_by_gid)
    spec = configured_assignment_spec(connection, assignment)
    worksheet_titles = [contact.worksheet for contact in contacts if contact.worksheet]
    snapshots = gradebook.read_snapshots(worksheet_titles, spec)
    staff_usernames = {
        entry.username.casefold()
        for entry in connection["roster"]
        if entry.role != "student"
    }

    drafts: list[SlackDraft] = []
    status_rows: list[dict[str, str]] = []
    for contact in contacts:
        status = "Ready"
        try:
            if not contact.worksheet:
                raise SyncError("Student worksheet is missing.")
            snapshot = snapshots[contact.worksheet]
            staff_test_copy = contact.username.casefold() in staff_usernames
            drafts.append(
                build_slack_draft(
                    contact,
                    spec,
                    snapshot,
                    staff_test_copy=staff_test_copy,
                    contact_name=str(config.get("slack_contact_name") or "your instructor"),
                )
            )
        except SyncError as exc:
            status = str(exc)
        status_rows.append(
            {
                "Student": contact.display_name,
                "Username": contact.username,
                "Worksheet": contact.worksheet or "Missing",
                "Slack ID": contact.slack_id or "Missing",
                "Gradebook link": "Ready" if contact.gradebook_link else "Missing",
                "Status": status,
            }
        )
    return {
        "key": f"{assignment}:{connection['fingerprint']}:staff={include_teaching_staff}",
        "assignment": assignment,
        "spec": spec,
        "drafts": drafts,
        "status_rows": status_rows,
    }


def render_slack_preview(connection: dict[str, Any], context: dict[str, Any]) -> None:
    drafts: list[SlackDraft] | None = st.session_state.get("slack_preview")
    if not drafts:
        return

    st.divider()
    st.subheader("Review Slack messages")
    st.dataframe(slack_preview_rows(drafts), width="stretch", hide_index=True)
    message_choice = st.selectbox(
        "Message preview",
        drafts,
        format_func=lambda draft: f"{draft.display_name} ({draft.username})",
        key=f"slack_message_preview:{context['key']}",
    )
    st.text_area("Message", value=message_choice.message, height=330, disabled=True)

    st.info(
        f"{len(drafts)} message(s) ready."
    )
    saved_token: str | None = None
    try:
        saved_token = load_slack_token(connection["config"])
    except LocalProfileError as exc:
        st.warning(str(exc))
    if saved_token:
        st.session_state.setdefault("slack_token_input", saved_token)
        st.caption("The Slack bot token saved for this semester is ready to use.")
    token = st.text_input(
        "Slack bot token",
        type="password",
        placeholder="xoxb-...",
        key="slack_token_input",
    )
    remember_token = st.checkbox(
        "Remember this Slack token on this Mac for this semester",
        value=True,
        key="remember_slack_token_checkbox",
    )
    understand = st.checkbox(
        "Looks right",
        key="slack_confirmation_checkbox",
    )
    if st.button(
        f"Send {len(drafts)} Slack notification(s)",
        type="primary",
        disabled=not (token.strip() and understand),
    ):
        try:
            gradebook: GoogleGradebookSession = connection["gradebook"]
            spec = context["spec"]
            stale: list[str] = []
            current_snapshots = gradebook.read_snapshots(
                [draft.worksheet for draft in drafts], spec
            )
            for draft in drafts:
                current = current_snapshots[draft.worksheet]
                if not snapshots_equal(current, draft.snapshot):
                    stale.append(draft.username)
            if stale:
                raise SyncError(
                    "Grades changed after the message preview for: "
                    + ", ".join(stale)
                    + ". Prepare the notification list again."
                )

            slack = SlackWebAPI(token)
            slack.test_auth()
            try:
                if remember_token:
                    save_slack_token(connection["config"], token)
                else:
                    forget_slack_token()
            except LocalProfileError as exc:
                st.warning(
                    "The token was accepted by Slack but could not be saved on this Mac: "
                    + str(exc)
                )
            results = [slack.send(draft) for draft in drafts]
            st.session_state["slack_send_results"] = results
            st.session_state["slack_preview"] = None
            st.session_state["clear_slack_secrets_on_next_run"] = True
            st.rerun()
        except SyncError as exc:
            st.error(str(exc))


def render_slack_workspace(connection: dict[str, Any]) -> None:
    if st.session_state.pop("clear_slack_secrets_on_next_run", False):
        st.session_state.pop("slack_token_input", None)
        st.session_state.pop("slack_confirmation_checkbox", None)

    st.subheader("Send Slack notifications")
    try:
        if load_slack_token(connection["config"]):
            token_status, token_action = st.columns([4, 1])
            token_status.caption("A Slack bot token is saved for this semester on this Mac.")
            if token_action.button("Forget token", width="stretch"):
                forget_slack_token()
                st.session_state.pop("slack_token_input", None)
                st.session_state.pop("remember_slack_token_checkbox", None)
                st.success("The saved Slack token was removed from this Mac.")
                st.rerun()
    except LocalProfileError as exc:
        st.warning(str(exc))
    previous_results = st.session_state.get("slack_send_results") or []
    if previous_results:
        succeeded = [result for result in previous_results if result.ok]
        failed = [result for result in previous_results if not result.ok]
        if succeeded:
            st.success(f"Sent {len(succeeded)} Slack notification(s).")
        if failed:
            st.error(f"{len(failed)} message(s) failed. Do not resend the successful recipients.")
        st.dataframe(
            [
                {
                    "Username": result.username,
                    "Slack ID": result.slack_id,
                    "Result": "Sent" if result.ok else "Failed",
                    "Details": result.detail,
                }
                for result in previous_results
            ],
            width="stretch",
            hide_index=True,
        )
    assignment = st.selectbox(
        "Assignment",
        connection["assignments"],
        key="slack_assignment_select",
    )
    include_staff = st.checkbox(
        "Include teaching staff for testing",
        value=False,
        key="slack_include_staff",
    )
    context_key = f"{assignment}:{connection['fingerprint']}:staff={include_staff}"
    if st.button("Prepare notification list", type="primary"):
        st.session_state.pop("slack_send_results", None)
        clear_slack_preview()
        try:
            st.session_state["slack_context"] = prepare_slack_context(
                connection, assignment, include_staff
            )
        except SyncError as exc:
            st.error(str(exc))

    context = st.session_state.get("slack_context")
    if not context or context.get("key") != context_key:
        st.info("Choose an assignment and prepare the notification list.")
        return

    status_rows = context["status_rows"]
    drafts: list[SlackDraft] = context["drafts"]
    ready_count = len(drafts)
    with st.expander(f"Notification readiness - {ready_count} ready / {len(status_rows)}", expanded=True):
        st.dataframe(status_rows, width="stretch", hide_index=True)
    if not drafts:
        return

    selected = st.multiselect(
        "Recipients",
        drafts,
        default=drafts,
        format_func=lambda draft: f"{draft.display_name} ({draft.username})",
        key=f"slack_recipients:{context_key}",
    )
    if st.button("Preview selected messages", type="primary"):
        if not selected:
            st.error("Select at least one recipient.")
        else:
            st.session_state["slack_preview"] = list(selected)
            st.session_state.pop("slack_confirmation_checkbox", None)

    render_slack_preview(connection, context)


st.title("SDS192 Grading Desk")

config = base_config()
render_connection_panel(config)
connection = st.session_state.get("connection")
if connection and not st.session_state.get("connection_editing"):
    # re-resolve slugs each rerun in case the Classroom 50 manifest changed
    connection["config"] = merge_classroom50_slugs(
        connection["config"],
        connection["assignments"],
        connection["classroom_assignments"],
    )
    view = st.radio(
        "Workspace",
        ["Grade assignments", "Send Slack notifications"],
        horizontal=True,
        label_visibility="collapsed",
    )
    if view == "Grade assignments":
        render_grading_workspace(connection)
    else:
        render_slack_workspace(connection)
elif st.session_state.get("connection_editing"):
    st.info("Update the semester settings in the sidebar.")
else:
    st.info("Connect to the gradebook to begin.")
