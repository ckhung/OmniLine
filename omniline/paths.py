"""OmniLine user-data path conventions."""

from __future__ import annotations

from pathlib import Path


def user_home() -> Path:
    """Return the user's operating-system home directory."""
    return Path.home()


def expand_user_path(value: str | Path) -> Path:
    """Expand ``~`` against OmniLine's logical home directory."""
    path = str(value)
    if path == "~":
        return user_home()
    if path.startswith("~/"):
        return user_home() / path[2:]
    return Path(path).expanduser()
