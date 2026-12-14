"""`reach service`: start the hub or this PC's agent at login, as the current user (no admin rights)."""
import os
import plistlib
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from .paths import data_dir

KINDS = ("agent", "hub")


def reach_command() -> list[str]:
    exe = shutil.which("reach")
    return [str(Path(exe).absolute())] if exe else [sys.executable, "-m", "reach"]


def plan(kind: str, extra=(), platform: str = sys.platform) -> dict:
    """What installing the service means on this OS: one file plus the commands that start it."""
    if kind not in KINDS:
        raise ValueError(f"choose one of: {', '.join(KINDS)}")
    log = data_dir() / "logs" / f"{kind}.log"
    argv = [*reach_command(), "--log-file", str(log), "up" if kind == "hub" else "agent", *extra]
    if platform.startswith("linux"):
        unit = f"reach-{kind}.service"
        path = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd" / "user" / unit
        exec_start = " ".join(shlex.quote(a) for a in argv).replace("%", "%%")
        content = (f"[Unit]\nDescription=Reach {kind}\nAfter=network-online.target\n\n"
                   f"[Service]\nExecStart={exec_start}\nRestart=always\nRestartSec=5\n\n"
                   "[Install]\nWantedBy=default.target\n")
        return {"path": path, "content": content, "log": log,
                "start": [["systemctl", "--user", "daemon-reload"], ["systemctl", "--user", "enable", "--now", unit]],
                "stop": [["systemctl", "--user", "disable", "--now", unit]],
                "note": "To keep it running while you are logged out: loginctl enable-linger"}
    if platform == "darwin":
        label = f"dev.reach.{kind}"
        path = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
        content = plistlib.dumps({"Label": label, "ProgramArguments": argv, "RunAtLoad": True,
                                  "KeepAlive": True}).decode()
        return {"path": path, "content": content, "log": log,
                "start": [["launchctl", "load", "-w", str(path)]],
                "stop": [["launchctl", "unload", "-w", str(path)]], "note": ""}
    if platform == "win32":
        appdata = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
        path = appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / f"reach-{kind}.vbs"
        line = subprocess.list2cmdline(argv).replace('"', '""')
        content = f'CreateObject("WScript.Shell").Run "{line}", 0, False\r\n'
        return {"path": path, "content": content, "log": log, "start": [["wscript.exe", str(path)]], "stop": [],
                "note": "It starts hidden each time you sign in. To stop it now, end 'reach' in Task Manager."}
    raise ValueError(f"no service support for {platform} yet; run `reach {argv[-1]}` yourself")


def _run_all(commands) -> bool:
    ok = True
    for cmd in commands:
        try:
            done = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"  could not run {cmd[0]}: {exc}")
            ok = False
            continue
        if done.returncode != 0:
            print(f"  {' '.join(cmd)} failed: {(done.stderr or done.stdout).strip()[:300]}")
            ok = False
    return ok


def install(kind: str, extra=(), dry_run: bool = False) -> int:
    p = plan(kind, extra)
    print(f"{'Would write' if dry_run else 'Writing'} {p['path']}:\n\n{p['content']}")
    if dry_run:
        for cmd in p["start"]:
            print("Would run: " + " ".join(cmd))
        return 0
    p["path"].parent.mkdir(parents=True, exist_ok=True)
    p["log"].parent.mkdir(parents=True, exist_ok=True)
    p["path"].write_text(p["content"], encoding="utf-8")
    ok = _run_all(p["start"])
    print(f"\nReach {kind} {'is running and ' if ok else ''}will start when you sign in. Log: {p['log']}")
    if p["note"]:
        print(p["note"])
    print(f"Undo this with: reach service remove {kind}")
    return 0 if ok else 1


def remove(kind: str) -> int:
    p = plan(kind)
    _run_all(p["stop"])
    if p["path"].exists():
        p["path"].unlink()
        print(f"Removed {p['path']}")
    else:
        print(f"Nothing to remove at {p['path']}")
    return 0
