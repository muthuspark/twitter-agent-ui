import json
import os
import re
import random
import subprocess
from dataclasses import dataclass
from typing import Any

from app.growth import GrowthValidationError, build_growth_action_command, build_post_command, extract_tweet_candidates


class ValidationError(Exception):
    pass


class CliExecutionError(Exception):
    pass


class CliTimeoutError(Exception):
    pass


class CliNotFoundError(Exception):
    pass


class InvalidCliOutputError(Exception):
    pass


@dataclass(frozen=True)
class CliResult:
    command: list[str]
    data: Any


# Find expressed workflow pain and solution requests, rather than broad AI commentary.
JOVIS_SEARCH_QUERIES: tuple[str, ...] = (
    '"chasing updates"',
    '"status updates" "hours"',
    '"weekly report" "manual"',
    '"decisions" "buried" "Slack"',
    '"decision log" "tool"',
    '"action items" "forgotten"',
    '"Slack" "Notion" "scattered"',
    '"meeting prep" "context"',
    '"investor updates" "hours"',
    '"project status" "without meetings"',
    '"assistant" "track commitments"',
    '"founder" "bottleneck" "decisions"',
    '"single source of truth" "looking for"',
)


def resolve_search_query(query: Any = None) -> str:
    text = str(query or "").strip()
    if text:
        return text
    return random.choice(JOVIS_SEARCH_QUERIES)


def _coerce_max(value: Any) -> int:
    if value in (None, ""):
        return 20
    try:
        max_value = int(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError("Max must be between 1 and 100") from exc
    if not 1 <= max_value <= 100:
        raise ValidationError("Max must be between 1 and 100")
    return max_value


def _parse_cli_response(completed: subprocess.CompletedProcess) -> Any:
    # twitter-cli 0.8.5 prints cookie progress before its JSON for write commands.
    # Only accept a complete JSON response at the end, never braces in a log line.
    data = None
    parsed = False
    try:
        data = json.loads(completed.stdout)
        parsed = True
    except json.JSONDecodeError:
        decoder = json.JSONDecoder()
        offset = 0
        for line in completed.stdout.splitlines(keepends=True):
            candidate = line.lstrip()
            if candidate.startswith(('{', '[')):
                start = offset + len(line) - len(candidate)
                try:
                    value, end = decoder.raw_decode(completed.stdout, start)
                    if not completed.stdout[end:].strip():
                        data, parsed = value, True
                        break
                except json.JSONDecodeError:
                    pass
            offset += len(line)

    if completed.returncode != 0 or (isinstance(data, dict) and data.get('ok') is False):
        error = data.get('error') if isinstance(data, dict) else None
        if isinstance(error, dict) and error.get('message'):
            code = str(error.get('code') or 'api_error')
            raise CliExecutionError(f"X request failed ({code}): {error['message']}")
        if isinstance(error, str) and error.strip():
            raise CliExecutionError(error)
        if 'Failed to init ClientTransaction' in completed.stderr:
            raise CliExecutionError(
                'The Twitter CLI failed and its X transaction setup reported an error. '
                'The warning alone does not confirm whether a post was published. '
                'Check your X profile before trying again to avoid a duplicate post.'
            )
        raise CliExecutionError(
            completed.stderr.strip() or completed.stdout.strip() or 'Twitter CLI command failed'
        )
    if not parsed:
        raise InvalidCliOutputError(
            'Twitter CLI returned invalid JSON. For posting commands, check your X profile '
            'before trying again to avoid a duplicate post.'
        )
    return data


def _twitter_cli_environment() -> dict[str, str]:
    from app.twitter_auth import cli_environment

    environment = os.environ.copy()
    environment.update(cli_environment())
    return environment


def _run_json_command(
    command: list[str], timeout: int = 25, *, environment: dict[str, str] | None = None
) -> CliResult:
    try:
        if environment is None:
            environment = os.environ.copy()
            if command and command[0] == "twitter":
                from app.twitter_auth import cli_environment

                environment.update(cli_environment())
            else:
                environment.pop("TWITTER_AUTH_TOKEN", None)
                environment.pop("TWITTER_CT0", None)
        completed = subprocess.run(
            command,
            env=environment,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise CliTimeoutError(
            "OpenCLI timed out. Check your X profile before retrying; the post may already be live."
            if command[0] != "twitter" else "The twitter command timed out"
        ) from exc
    except FileNotFoundError as exc:
        raise CliNotFoundError(
            "OpenCLI was not found. Install it and keep Chrome open with the OpenCLI extension connected."
            if command[0] != "twitter" else "The twitter CLI was not found on PATH"
        ) from exc
    except OSError as exc:
        raise CliNotFoundError(f"Could not start {command[0]}. Check its installation and executable permissions.") from exc

    data = _parse_cli_response(completed)
    return CliResult(command=command, data=data)


def search_tweets(query: Any = None, limit: Any = 20) -> CliResult:
    command = ["twitter", "search", resolve_search_query(query), "--max", str(_coerce_max(limit)), "--json"]
    for attempt in range(2):
        try:
            return _run_json_command(command, timeout=60)
        except CliExecutionError as exc:
            if attempt or not any(marker in str(exc).lower() for marker in ("not_found", "http 404")):
                raise
    raise CliExecutionError("Twitter search failed after retrying the X search endpoint.")


def run_growth_action(action: str, tweet_id: str, comment_text: str | None = None, *, environment: dict[str, str] | None = None) -> CliResult:
    command = build_growth_action_command(action, tweet_id, comment_text)
    if action == "comment":
        if not re.fullmatch(r"[0-9]{1,30}", str(tweet_id).strip()):
            raise GrowthValidationError("Tweet id must contain only digits")
        return _run_opencli_write("reply", f"https://x.com/i/status/{str(tweet_id).strip()}", command[3])
    return _run_json_command(command, environment=environment)


def get_twitter_account_identity(*, environment: dict[str, str] | None = None) -> tuple[str, str | None]:
    profile_data = _run_json_command(["twitter", "whoami", "--json"], environment=environment).data
    if not isinstance(profile_data, dict):
        raise InvalidCliOutputError("Twitter CLI did not return the authenticated account id")
    profile_data = profile_data.get("data") or profile_data
    if not isinstance(profile_data, dict):
        raise InvalidCliOutputError("Twitter CLI did not return the authenticated account id")
    profile = profile_data.get("user", profile_data) if isinstance(profile_data, dict) else {}
    account_id = (profile.get("id") or profile.get("id_str") or profile.get("userId")
                  or profile.get("user_id")) if isinstance(profile, dict) else None
    if (isinstance(account_id, bool) or not isinstance(account_id, (str, int))
            or not str(account_id).isascii() or not str(account_id).isdigit()):
        raise InvalidCliOutputError("Twitter CLI did not return the authenticated account id")
    handle = profile.get("screenName") or profile.get("username")
    return str(account_id).strip(), str(handle) if isinstance(handle, str) and handle else None


def get_twitter_account_id(*, environment: dict[str, str] | None = None) -> str:
    return get_twitter_account_identity(environment=environment)[0]


def _run_opencli_write(action: str, *args: str) -> CliResult:
    command = [os.environ.get("OPENCLI_PATH") or "opencli", "twitter", action, *args,
               "-f", "json", "--window", "background"]
    # Never retry a write or fall back to another transport after an uncertain result.
    environment = os.environ.copy()
    environment.pop("TWITTER_AUTH_TOKEN", None)
    environment.pop("TWITTER_CT0", None)
    result = _run_json_command(command, timeout=120, environment=environment)
    envelope = result.data
    rows = envelope.get("data") if isinstance(envelope, dict) else None
    if (not isinstance(envelope, dict) or envelope.get("ok") is not True
            or not isinstance(rows, list) or len(rows) != 1
            or not isinstance(rows[0], dict) or rows[0].get("status") != "success"):
        raise InvalidCliOutputError(
            "OpenCLI did not confirm publication. Check your X profile before retrying to avoid a duplicate."
        )
    return CliResult(command=command, data={"ok": True, "data": rows[0]})


def run_post_action(post_text: str) -> CliResult:
    command = build_post_command(post_text)
    return _run_opencli_write("post", command[2])


def fetch_recent_liked_posts(limit: int = 20, environment: dict[str, str] | None = None, *, handle: str | None = None) -> list[dict[str, Any]]:
    environment = _twitter_cli_environment() if environment is None else environment
    if handle is None:
        identity = _run_json_command(["twitter", "whoami", "--json"], environment=environment).data
        if not isinstance(identity, dict):
            raise InvalidCliOutputError("Twitter CLI did not return the authenticated username")
        profile = identity.get("data") or identity
        if not isinstance(profile, dict):
            raise InvalidCliOutputError("Twitter CLI did not return the authenticated username")
        profile = profile.get("user", profile)
        if not isinstance(profile, dict):
            raise InvalidCliOutputError("Twitter CLI did not return the authenticated username")
        handle = profile.get("screenName") or profile.get("username")
    if not isinstance(handle, str) or not handle.strip():
        raise InvalidCliOutputError("Twitter CLI did not return the authenticated username")
    result = _run_json_command(
        ["twitter", "likes", handle, "--max", str(limit), "--json"], environment=environment
    )
    if result.data.get("ok") is False:
        raise CliExecutionError("Unable to fetch recently liked posts from X")
    return extract_tweet_candidates(result.data, "")[:limit]


def fetch_recent_bookmarked_posts(limit: int = 100, environment: dict[str, str] | None = None) -> list[dict[str, Any]]:
    environment = _twitter_cli_environment() if environment is None else environment
    result = _run_json_command(["twitter", "bookmarks", "--max", str(_coerce_max(limit)), "--json"], environment=environment)
    if result.data.get("ok") is False:
        raise CliExecutionError("Unable to fetch bookmarked posts from X")
    return extract_tweet_candidates(result.data, "")[:limit]
