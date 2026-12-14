"""Where Reach keeps its files on each operating system."""
import os
import sys
from pathlib import Path


def config_dir() -> Path:
    if os.environ.get("REACH_CONFIG_DIR"):
        return Path(os.environ["REACH_CONFIG_DIR"])
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / "reach"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "reach"
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "reach"


def data_dir() -> Path:
    if os.environ.get("REACH_DATA_DIR"):
        return Path(os.environ["REACH_DATA_DIR"])
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "reach"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "reach"
    return Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "reach"


def write_private(path: Path, text: str) -> None:
    """Write a file only the current user can read (tokens, secrets)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)
