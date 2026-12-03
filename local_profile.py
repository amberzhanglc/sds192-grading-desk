"""Persist one semester profile in a private per-user application folder."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Mapping


PROFILE_FIELDS = ("organization", "classroom_slug", "spreadsheet_id")


class LocalProfileError(RuntimeError):
    pass


def application_support_dir() -> Path:
    return (
        Path.home()
        / "Library"
        / "Application Support"
        / "SDS192 Grading Desk"
    )


def default_profile_path() -> Path:
    return application_support_dir() / "semester.json"


def default_credentials_path() -> Path:
    return application_support_dir() / "google-service-account.json"


def default_slack_token_path() -> Path:
    return application_support_dir() / "slack-bot-token.json"


def default_github_token_path() -> Path:
    return application_support_dir() / "github-token.json"


def semester_identity(settings: Mapping[str, Any]) -> str:
    """Return a non-secret identifier tying a saved token to one semester."""
    profile = {field: str(settings.get(field) or "").strip() for field in PROFILE_FIELDS}
    if not all(profile.values()):
        raise LocalProfileError("Organization, classroom slug, and Google Sheet are required.")
    payload = json.dumps(profile, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(payload).hexdigest()


def _write_private_json(target: Path, value: Mapping[str, Any]) -> Path:
    try:
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(target.parent, 0o700)
        temporary = target.with_suffix(target.suffix + ".tmp")
        temporary.write_text(json.dumps(dict(value), indent=2) + "\n", encoding="utf-8")
        os.chmod(temporary, 0o600)
        temporary.replace(target)
        os.chmod(target, 0o600)
    except OSError as exc:
        raise LocalProfileError(f"Could not save the local semester connection: {exc}") from exc
    return target


def load_semester_profile(path: Path | None = None) -> dict[str, str] | None:
    target = path or default_profile_path()
    if not target.exists():
        return None
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise LocalProfileError(f"Could not read the saved semester profile: {exc}") from exc
    if not isinstance(raw, dict):
        raise LocalProfileError("The saved semester profile is not valid.")
    profile = {field: str(raw.get(field) or "").strip() for field in PROFILE_FIELDS}
    if not all(profile.values()):
        raise LocalProfileError("The saved semester profile is incomplete.")
    return profile


def save_semester_profile(
    settings: Mapping[str, Any], path: Path | None = None
) -> Path:
    profile = {field: str(settings.get(field) or "").strip() for field in PROFILE_FIELDS}
    if not all(profile.values()):
        raise LocalProfileError("Organization, classroom slug, and Google Sheet are required.")
    return _write_private_json(path or default_profile_path(), profile)


def load_google_credentials(path: Path | None = None) -> dict[str, Any] | None:
    target = path or default_credentials_path()
    if not target.exists():
        return None
    try:
        credentials = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise LocalProfileError(f"Could not read the saved Google key: {exc}") from exc
    if (
        not isinstance(credentials, dict)
        or not credentials.get("client_email")
        or not credentials.get("private_key")
    ):
        raise LocalProfileError("The saved Google service-account key is incomplete.")
    return credentials


def save_google_credentials(
    credentials: Mapping[str, Any], path: Path | None = None
) -> Path:
    if not credentials.get("client_email") or not credentials.get("private_key"):
        raise LocalProfileError("The uploaded Google service-account key is incomplete.")
    return _write_private_json(path or default_credentials_path(), credentials)


def remember_semester(
    settings: Mapping[str, Any],
    credentials: Mapping[str, Any],
    profile_path: Path | None = None,
    credentials_path: Path | None = None,
) -> tuple[Path, Path]:
    """Save the credential first, then the non-secret semester profile."""
    saved_credentials = save_google_credentials(credentials, credentials_path)
    saved_profile = save_semester_profile(settings, profile_path)
    return saved_profile, saved_credentials


def load_slack_token(
    settings: Mapping[str, Any], path: Path | None = None
) -> str | None:
    """Load a bot token only when it belongs to the active semester profile."""
    target = path or default_slack_token_path()
    if not target.exists():
        return None
    try:
        saved = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise LocalProfileError(f"Could not read the saved Slack token: {exc}") from exc
    if not isinstance(saved, dict):
        raise LocalProfileError("The saved Slack token is not valid.")
    if str(saved.get("semester") or "") != semester_identity(settings):
        return None
    token = str(saved.get("token") or "").strip()
    if not token.startswith("xoxb-"):
        raise LocalProfileError("The saved Slack token is not a Bot User OAuth Token.")
    return token


def save_slack_token(
    settings: Mapping[str, Any], token: str, path: Path | None = None
) -> Path:
    """Save one semester's Slack bot token in the private app-support folder."""
    normalized = str(token or "").strip()
    if not normalized.startswith("xoxb-"):
        raise LocalProfileError("Slack token must be a Bot User OAuth Token beginning with xoxb-.")
    return _write_private_json(
        path or default_slack_token_path(),
        {"semester": semester_identity(settings), "token": normalized},
    )


def forget_slack_token(path: Path | None = None) -> None:
    target = path or default_slack_token_path()
    try:
        target.unlink(missing_ok=True)
    except OSError as exc:
        raise LocalProfileError(f"Could not remove the saved Slack token: {exc}") from exc


def load_github_token(
    settings: Mapping[str, Any], path: Path | None = None
) -> str | None:
    """Load a GitHub token only when it belongs to the active semester profile."""
    target = path or default_github_token_path()
    if not target.exists():
        return None
    try:
        saved = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise LocalProfileError(f"Could not read the saved GitHub token: {exc}") from exc
    if not isinstance(saved, dict):
        raise LocalProfileError("The saved GitHub token is not valid.")
    if str(saved.get("semester") or "") != semester_identity(settings):
        return None
    token = str(saved.get("token") or "").strip()
    if len(token) < 20:
        raise LocalProfileError("The saved GitHub token is incomplete.")
    return token


def save_github_token(
    settings: Mapping[str, Any], token: str, path: Path | None = None
) -> Path:
    """Save one semester's GitHub token in the private app-support folder."""
    normalized = str(token or "").strip()
    if len(normalized) < 20:
        raise LocalProfileError("The GitHub token appears to be incomplete.")
    return _write_private_json(
        path or default_github_token_path(),
        {"semester": semester_identity(settings), "token": normalized},
    )


def forget_github_token(path: Path | None = None) -> None:
    target = path or default_github_token_path()
    try:
        target.unlink(missing_ok=True)
    except OSError as exc:
        raise LocalProfileError(f"Could not remove the saved GitHub token: {exc}") from exc
