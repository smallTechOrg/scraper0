"""The agent's files: `config.json` (the runner token, mode 0600) and the dedicated Chrome profile directory, under
`~/.scraper0/agent/` (override: `--home` or `$SCRAPER0_AGENT_HOME`). The token is stored in clear, like
`~/.aws/credentials`, so the agent refuses a config file that group or others can read, and a home directory that
was already there and is open to them (it only sets the mode of a directory it creates)."""
from __future__ import annotations

import json
import os
import secrets
from pathlib import Path

HOME_ENV = "SCRAPER0_AGENT_HOME"
CONFIG_NAME = "config.json"
PROFILE_NAME = "chrome-profile"
_POSIX = os.name == "posix"          # Windows is best effort: no mode bits to check there


class InsecureConfig(Exception):
    """config.json is readable by group or others."""


class InsecureHome(Exception):
    """A directory that was already there is open to group or others: the agent does not change its mode."""


def home_dir(home: str | os.PathLike | None = None) -> Path:
    raw = home or os.environ.get(HOME_ENV) or (Path.home() / ".scraper0" / "agent")
    return Path(raw).expanduser()


def _private_dir(path: Path) -> Path:
    """`path` as a directory only its owner can enter. One the agent creates is made 0700. One that already exists
    is never changed (it may be a directory the person uses for other things): it is refused when group or others
    have any access to it. Raises InsecureHome."""
    try:
        path.mkdir(mode=0o700, parents=True)
    except FileExistsError:
        if not path.is_dir():
            raise InsecureHome(f"{path} is not a directory. Choose another --home.") from None
        mode = path.stat().st_mode & 0o777
        if _POSIX and mode & 0o077:
            raise InsecureHome(f"{path} already exists and is open to group or others (mode {mode:03o}). The agent "
                               f"keeps the runner token and a signed-in Chrome profile there and does not change a "
                               f"directory it did not create. Use a new directory, or run: chmod 700 {path}") from None
        return path
    if _POSIX:
        path.chmod(0o700)             # mkdir's mode is cut by the umask
    return path


def check_home(home: str | os.PathLike | None = None) -> None:
    """Raise InsecureHome now if `ensure_home` would refuse the directory; nothing is created."""
    path = home_dir(home)
    if path.exists():
        _private_dir(path)


def ensure_home(home: str | os.PathLike | None = None) -> Path:
    return _private_dir(home_dir(home))


def profile_dir(home: str | os.PathLike | None = None) -> Path:
    return _private_dir(ensure_home(home) / PROFILE_NAME)


def config_path(home: str | os.PathLike | None = None) -> Path:
    return home_dir(home) / CONFIG_NAME


def load(home: str | os.PathLike | None = None) -> dict | None:
    """The pairing, or None when this machine is not paired. Raises InsecureConfig when the file is readable by
    group or others, and ValueError when it is not a pairing."""
    path = config_path(home)
    try:
        mode = path.stat().st_mode & 0o777
    except FileNotFoundError:
        return None
    if _POSIX and mode & 0o077:
        raise InsecureConfig(f"{path} holds the runner token and is readable by others (mode {mode:03o}). "
                             f"Fix it with: chmod 600 {path}")
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ValueError(f"{path} cannot be read ({type(e).__name__}). Remove it and pair again.") from None
    if not isinstance(cfg, dict) or not cfg.get("token") or not cfg.get("server_url"):
        raise ValueError(f"{path} is not a pairing. Remove it and pair again.")
    return cfg


def save(home: str | os.PathLike | None, cfg: dict) -> Path:
    """Write config.json with mode 0600: to a temp file created with that mode, then renamed over the target."""
    path = ensure_home(home) / CONFIG_NAME
    tmp = path.with_name(f".{CONFIG_NAME}.{secrets.token_hex(6)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
            f.write("\n")
        if _POSIX:
            os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return path


def delete(home: str | os.PathLike | None = None) -> bool:
    """Remove config.json (the Chrome profile is kept). → whether there was one."""
    path = config_path(home)
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True
