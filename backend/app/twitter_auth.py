"""Local storage for Twitter CLI session credentials entered in the app."""

import json
import os
import secrets
import getpass
import subprocess
from pathlib import Path
import tempfile
from contextlib import contextmanager


class CredentialsReadError(RuntimeError):
    """Saved credentials exist but cannot be read safely."""

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None


@contextmanager
def _exclusive_file_lock(path: Path):
    with path.open("a+b") as lock_file:
        if fcntl is not None:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        else:
            import msvcrt

            lock_file.seek(0, os.SEEK_END)
            if lock_file.tell() == 0:
                lock_file.write(b"\0")
                lock_file.flush()
            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)


def _set_private_mode(fd: int, path: str) -> None:
    try:
        os.fchmod(fd, 0o600)
    except (AttributeError, OSError):
        pass
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    if os.name == "nt":
        domain = os.environ.get("USERDOMAIN", "")
        username = getpass.getuser()
        account = f"{domain}\\{username}" if domain else username
        try:
            subprocess.run(
                ["icacls", path, "/inheritance:r", "/grant:r", f"{account}:(F)"],
                check=True, capture_output=True, text=True,
            )
        except subprocess.CalledProcessError as exc:
            raise OSError("Unable to restrict Windows file permissions.") from exc


def _auth_path() -> Path:
    configured = os.environ.get("TWITTER_AUTH_FILE")
    if configured:
        return Path(configured).expanduser()
    return Path.home() / ".config" / "twitter-agent-ui" / "twitter-auth.json"


def _read_saved() -> dict[str, str]:
    try:
        data = json.loads(_auth_path().read_text())
    except (FileNotFoundError, NotADirectoryError):
        return {}
    except (OSError, RuntimeError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise CredentialsReadError("Saved X credentials could not be read. Check file permissions or remove the saved credential file.") from exc
    if not isinstance(data, dict):
        raise CredentialsReadError("Saved X credentials are malformed. Remove them in Settings and save a complete cookie pair.")
    saved = {
        key: data[key].strip()
        for key in ("TWITTER_AUTH_TOKEN", "TWITTER_CT0")
        if isinstance(data.get(key), str) and data[key].strip() and "\x00" not in data[key]
    }
    try:
        for value in saved.values():
            value.encode("utf-8", "strict")
    except UnicodeEncodeError as exc:
        raise CredentialsReadError("Saved X credentials contain invalid Unicode characters.") from exc
    if set(saved) != {"TWITTER_AUTH_TOKEN", "TWITTER_CT0"}:
        raise CredentialsReadError("Saved X credentials are incomplete. Remove them in Settings and save a complete cookie pair.")
    return saved


def credentials() -> dict[str, str]:
    saved = _read_saved()
    if all(saved.get(key) for key in ("TWITTER_AUTH_TOKEN", "TWITTER_CT0")):
        return {key: saved[key] for key in ("TWITTER_AUTH_TOKEN", "TWITTER_CT0")}
    return {key: os.environ.get(key, "") for key in ("TWITTER_AUTH_TOKEN", "TWITTER_CT0")}


def status() -> dict[str, bool]:
    saved = _read_saved()
    if all(saved.get(key) for key in ("TWITTER_AUTH_TOKEN", "TWITTER_CT0")):
        values = saved
    else:
        values = {key: os.environ.get(key, "") for key in ("TWITTER_AUTH_TOKEN", "TWITTER_CT0")}
    return {
        "configured": bool(values["TWITTER_AUTH_TOKEN"] and values["TWITTER_CT0"]),
        "managed_in_app": values is saved,
        "saved_in_app": bool(saved),
    }


def owner_session_secret() -> bytes:
    """Return a per-install signing key shared by all local API workers."""
    auth_path = _auth_path()
    path = auth_path.with_name(auth_path.name + ".owner-session.key")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = path.with_suffix(path.suffix + ".lock")
    with _exclusive_file_lock(lock_path):
        try:
            secret = path.read_bytes()
            if len(secret) == 32:
                return secret
        except FileNotFoundError:
            pass
        secret = secrets.token_bytes(32)
        fd, temporary = tempfile.mkstemp(prefix=".owner-session-", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                _set_private_mode(stream.fileno(), temporary)
                stream.write(secret)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            return secret
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


def save(auth_token: str, ct0: str) -> None:
    path = _auth_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=".twitter-auth-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            _set_private_mode(stream.fileno(), temporary)
            json.dump({"TWITTER_AUTH_TOKEN": auth_token, "TWITTER_CT0": ct0}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def clear() -> None:
    try:
        _auth_path().unlink()
    except FileNotFoundError:
        pass


def saved_file_present() -> bool:
    try:
        _auth_path().stat()
        return True
    except FileNotFoundError:
        return False
    except PermissionError:
        return True


def cli_environment() -> dict[str, str]:
    return {key: value for key, value in credentials().items() if value}
