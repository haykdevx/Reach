"""What an agent can do on its own PC. Every change is saved first so it can be undone."""
import base64
import getpass
import os
import platform
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

from ..protocol import DEFAULT_TIMEOUT, MAX_OUTPUT, MAX_READ, MAX_TIMEOUT, TOOLS
from . import fence
from .snapshots import Snapshots, UndoError


class Refused(Exception):
    """The PC itself says no (its own limits), whatever the hub decided."""


def _clip(text: str) -> str:
    if len(text) <= MAX_OUTPUT:
        return text
    head = 8 * 1024
    cut = len(text) - MAX_OUTPUT
    return text[:head] + f"\n... [{cut} characters cut] ...\n" + text[-(MAX_OUTPUT - head):]


def _top_missing(path: Path):
    """The highest folder above `path` that does not exist yet (None if all exist)."""
    top = None
    for parent in path.parents:
        if parent.exists():
            break
        top = parent
    return top


def _exists(path: Path) -> bool:
    return path.exists() or path.is_symlink()


class Executor:
    def __init__(self, data_dir: Path, caps=("read", "write", "run"), roots=None, protected=(), namespace=""):
        data_dir = Path(data_dir)
        # Reach's own files: the AI may not read the PC's secret, the owner token or wipe undo history.
        self.protected = [data_dir, *(Path(p) for p in protected)]
        self.snap = Snapshots(data_dir / "undo" / (namespace or "local"), skip=self.is_protected)
        self.caps = set(caps)
        self.roots = [Path(r).expanduser() for r in (roots or [])]

    def is_protected(self, path) -> bool:
        return fence.identity(path) in fence.ids(self.protected)

    def execute(self, action_id, tool: str, args: dict) -> dict:
        if tool not in TOOLS:
            return {"ok": False, "error": f"unknown tool {tool}"}
        risk = TOOLS[tool]
        if risk not in self.caps:
            return {"ok": False, "error": f"this PC does not allow {risk} actions (set on the PC itself)"}
        try:
            result, undoable, note = getattr(self, "t_" + tool)(int(action_id), dict(args or {}))
        except Refused as exc:
            return {"ok": False, "error": str(exc)}
        except (OSError, UndoError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        return {"ok": True, "result": result, "undoable": bool(undoable), "undo_note": note}

    # ---- helpers ---------------------------------------------------------
    def _path(self, args: dict, key: str = "path", changes: bool = False) -> Path:
        raw = args.get(key)
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError(f"'{key}' is required")
        p = Path(os.path.expandvars(os.path.expanduser(raw.strip())))
        if not p.is_absolute():
            p = Path.home() / p
        p = Path(os.path.abspath(p))
        self._check(p, changes)
        return p

    def _check(self, p: Path, changes: bool) -> None:
        if fence.inside(p, self.protected):
            raise Refused(f"{p} belongs to Reach itself and is off limits")
        if changes and not p.is_symlink() and fence.holds(p, self.protected):
            raise Refused(f"{p} holds Reach's own files, so it cannot be moved or deleted")
        if self.roots and not fence.inside(p, self.roots):
            allowed = ", ".join(str(r) for r in self.roots)
            raise Refused(f"{p} is outside the folders this PC allows ({allowed})")

    def _change(self, action_id, steps, work):
        """Write down how to undo, then make the change. If the change fails, put things back."""
        self.snap.save(action_id, steps)
        try:
            return work()
        except BaseException:
            try:
                self.snap.undo(action_id)
            except (OSError, UndoError):
                pass
            self.snap.forget(action_id)
            raise

    # ---- read ------------------------------------------------------------
    def t_system_info(self, action_id, args):
        du = shutil.disk_usage(Path.home())
        info = {
            "hostname": socket.gethostname(),
            "os": platform.system(),
            "release": platform.release(),
            "arch": platform.machine(),
            "user": getpass.getuser(),
            "home": str(Path.home()),
            "cpus": os.cpu_count(),
            "disk_home_gb": {"total": round(du.total / 1e9, 1), "free": round(du.free / 1e9, 1)},
            "local_time": time.strftime("%Y-%m-%d %H:%M:%S %z"),
        }
        return info, False, ""

    def t_list_dir(self, action_id, args):
        p = self._path(args)
        limit = max(1, min(int(args.get("limit") or 500), 2000))
        entries = []
        with os.scandir(p) as it:
            for entry in it:
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                kind = ("link" if entry.is_symlink() else "dir" if entry.is_dir(follow_symlinks=False)
                        else "file" if entry.is_file(follow_symlinks=False) else "other")
                entries.append({"name": entry.name, "type": kind, "size": st.st_size,
                                "modified": time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime))})
        entries.sort(key=lambda e: (e["type"] != "dir", e["name"].lower()))
        return {"path": str(p), "count": len(entries), "entries": entries[:limit],
                "truncated": len(entries) > limit}, False, ""

    def t_read_file(self, action_id, args):
        p = self._path(args)
        offset = max(0, int(args.get("offset") or 0))
        size = p.stat().st_size
        with open(p, "rb") as fh:
            fh.seek(offset)
            data = fh.read(MAX_READ)
        if b"\0" in data[:8192]:
            return {"path": str(p), "size": size, "binary": True,
                    "content": "(binary file; not shown)"}, False, ""
        return {"path": str(p), "size": size, "offset": offset,
                "content": data.decode("utf-8", errors="replace"),
                "truncated": offset + len(data) < size}, False, ""

    # ---- write -----------------------------------------------------------
    def t_write_file(self, action_id, args):
        p = self._path(args, changes=True)
        if p.is_symlink():  # write through the link, like an editor does
            p = Path(os.path.realpath(p))
            self._check(p, True)
        content = args.get("content")
        if not isinstance(content, str):
            raise ValueError("'content' must be text")
        if p.is_dir():
            raise ValueError(f"{p} is a folder")
        top = _top_missing(p)
        steps = [{"op": "restore", "path": str(top), "before": {"type": "absent"}}] if top else \
                [{"op": "restore", "path": str(p), "before": self.snap.describe(p)}]
        existed = p.exists()
        data = content.encode("utf-8")

        def work():
            p.parent.mkdir(parents=True, exist_ok=True)
            if args.get("append"):
                with open(p, "ab") as fh:
                    fh.write(data)
                return
            tmp = p.with_name(f".{p.name}.reach-tmp")
            with open(tmp, "wb") as fh:
                fh.write(data)
            if existed:
                shutil.copymode(p, tmp)
            os.replace(tmp, p)
        self._change(action_id, steps, work)
        return {"path": str(p), "bytes": len(data), "created": not existed,
                "appended": bool(args.get("append"))}, True, ""

    def t_make_dir(self, action_id, args):
        p = self._path(args, changes=True)
        if p.is_dir():
            return {"path": str(p), "created": False}, False, "it already existed"
        top = _top_missing(p) or p
        self._change(action_id, [{"op": "restore", "path": str(top), "before": {"type": "absent"}}],
                     lambda: p.mkdir(parents=True))
        return {"path": str(p), "created": True}, True, ""

    def t_move_path(self, action_id, args):
        src, dest = self._path(args, "source", changes=True), self._path(args, "destination", changes=True)
        if not _exists(src):
            raise ValueError(f"{src} does not exist")
        if dest.is_dir() and not dest.is_symlink():
            dest = dest / src.name
            self._check(dest, True)  # the final name gets the same checks as the one asked for
        steps, prepare = [], None
        top = _top_missing(dest)
        if top:
            steps.append({"op": "restore", "path": str(top), "before": {"type": "absent"}})
        if _exists(dest):
            if not args.get("overwrite"):
                raise ValueError(f"{dest} already exists (pass overwrite to replace it)")
            if dest.is_dir() and not dest.is_symlink():
                kept = self.snap.trash_path(action_id, dest)
                steps.append({"op": "move_back", "from": str(dest), "to": str(kept)})

                def prepare():
                    kept.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(dest), str(kept))
            else:
                steps.append({"op": "restore", "path": str(dest), "before": self.snap.describe(dest)})
                prepare = dest.unlink  # a file or a link: saved above; never follow a link here
        steps.append({"op": "move_back", "from": str(src), "to": str(dest)})

        def work():
            if prepare:
                prepare()
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dest))
        self._change(action_id, steps, work)
        return {"source": str(src), "destination": str(dest)}, True, ""

    def t_delete_path(self, action_id, args):
        p = self._path(args, changes=True)
        if not _exists(p):
            raise ValueError(f"{p} does not exist")
        if fence.identity(p) in (fence.identity(Path.home()), fence.identity(Path(p.anchor))):
            raise Refused(f"Reach will not delete {p}")
        kept = self.snap.trash_path(action_id, p)

        def work():
            kept.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(p), str(kept))
        self._change(action_id, [{"op": "move_back", "from": str(p), "to": str(kept)}], work)
        return {"deleted": str(p), "kept": "in Reach's trash; undo brings it back"}, True, ""

    def t_undo(self, action_id, args):
        target = int(args["action"])
        report = self.snap.undo(target)
        if report["problems"] and not report["restored"]:
            raise UndoError("; ".join(report["problems"]))
        report["undone"] = target
        return report, False, ""

    # ---- run -------------------------------------------------------------
    def t_run_command(self, action_id, args):
        command = args.get("command")
        if not isinstance(command, str) or not command.strip():
            raise ValueError("'command' is required")
        timeout = max(1, min(int(args.get("timeout") or DEFAULT_TIMEOUT), MAX_TIMEOUT))
        cwd = self._path(args, "cwd") if args.get("cwd") else Path.home()
        if not cwd.is_dir():
            raise ValueError(f"{cwd} is not a folder")
        step, note = None, "no folder given, so this command cannot be undone"
        if args.get("cwd") and args.get("snapshot", True) is not False:
            step, why = self.snap.snapshot_tree(cwd)
            note = (f"undo restores the files in {cwd}; changes outside it are not covered" if step
                    else f"cannot be undone: {why}")
            if step and step["skipped"]:
                names = sorted({Path(r).name for r in step["skipped"]})
                note += f"; {', '.join(names[:4])} folders are left as they are"
        elif args.get("cwd"):
            note = "snapshot was turned off, so this command cannot be undone"
        if step:
            self.snap.save(action_id, [step], note)
        started = time.monotonic()
        try:
            code, out, err, timed_out = self._spawn(command, cwd, timeout, args.get("shell"))
        except BaseException:
            if step:
                self.snap.forget(action_id)  # it never ran, so there is nothing to undo
            raise
        result = {"exit_code": code, "stdout": _clip(out), "stderr": _clip(err), "timed_out": timed_out,
                  "seconds": round(time.monotonic() - started, 2), "cwd": str(cwd)}
        return result, bool(step), note

    @staticmethod
    def _command_line(command: str, shell):
        if sys.platform == "win32":
            if shell == "cmd":
                # cmd.exe has its own quoting rules, so it gets the line exactly as written.
                return f'cmd.exe /d /s /c "chcp 65001 >nul & {command}"'
            script = "[Console]::OutputEncoding = [Text.Encoding]::UTF8\n" + command
            encoded = base64.b64encode(script.encode("utf-16-le")).decode()
            return ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded]
        if shell in ("bash", "zsh", "sh", "fish"):
            found = shutil.which(shell)
            if found:
                return [found, "-c", command]
        return [shutil.which("bash") or "/bin/sh", "-c", command]

    def _spawn(self, command, cwd, timeout, shell):
        kwargs = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        proc = subprocess.Popen(self._command_line(command, shell), cwd=cwd, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs)
        timed_out = False
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            self._kill_tree(proc)
            try:
                out, err = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                # Something it started in the background still holds the output open; stop waiting for it.
                for pipe in (proc.stdout, proc.stderr):
                    pipe.close()
                proc.wait(timeout=5)
                out, err = b"", b"(output lost: a background process it started kept running)"
        return (proc.returncode, out.decode("utf-8", errors="replace"),
                err.decode("utf-8", errors="replace"), timed_out)

    @staticmethod
    def _kill_tree(proc):
        try:
            if sys.platform == "win32":
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
            else:
                os.killpg(proc.pid, signal.SIGKILL)
        except (OSError, ProcessLookupError):
            proc.kill()
