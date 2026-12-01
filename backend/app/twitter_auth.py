"""Local storage for Twitter CLI session credentials entered in the app."""

import json
import os
from pathlib import Path
import tempfile


def _auth_path() -> Path:
    configured = os.environ.get("TWITTER_AUTH_FILE")
    if configured:
        return Path(configured).expanduser()
    return Path.home() / ".config" / "twitter-agent-ui" / "twitter-auth.json"


def _read_saved() -> dict[str, str]:
    try:
        data = json.loads(_auth_path().read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        key: data[key].strip()
        for key in ("TWITTER_AUTH_TOKEN", "TWITTER_CT0")
        if isinstance(data.get(key), str) and data[key].strip()
    }


def credentials() -> dict[str, str]:
    saved = _read_saved()
    return {
        key: saved.get(key) or os.environ.get(key, "")
        for key in ("TWITTER_AUTH_TOKEN", "TWITTER_CT0")
    }


def status() -> dict[str, bool]:
    values = credentials()
    return {
        "configured": bool(values["TWITTER_AUTH_TOKEN"] and values["TWITTER_CT0"]),
        "managed_in_app": bool(_read_saved()),
    }


def save(auth_token: str, ct0: str) -> None:
    path = _auth_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=".twitter-auth-", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as stream:
            json.dump({"TWITTER_AUTH_TOKEN": auth_token, "TWITTER_CT0": ct0}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def clear() -> None:
    try:
        _auth_path().unlink()
    except FileNotFoundError:
        pass


def cli_environment() -> dict[str, str]:
    return {key: value for key, value in credentials().items() if value}
