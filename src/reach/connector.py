"""`reach mcp`: the bridge between an AI app (Claude Code, Claude Desktop, Cursor, ...) and the hub.

It speaks the Model Context Protocol over stdin/stdout and uses only the
standard library, so any AI app that supports MCP servers can launch it.
"""
import json
import os
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from . import __version__

PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
INSTRUCTIONS = (
    "Reach lets you work on the user's own computers. Call reach_machines first to see which PCs exist. "
    "Reading is usually allowed straight away; changes and commands may wait for the owner's approval. "
    "When a call says it is waiting, tell the user and call reach_check later instead of retrying. "
    "If the owner says no, do not try the same thing another way: ask them. Always fill in `reason`, "
    "the owner sees it when deciding. Give `cwd` to reach_run so the command can be undone. "
    "Every action is recorded and the owner can read the record."
)


def _s(desc, **extra):
    return {"type": "string", "description": desc, **extra}


MACHINE = _s("Name of the PC, as shown by reach_machines")
REASON = _s("One sentence for the owner: why you want to do this")


def _tool(name, desc, props, required=(), read_only=False, destructive=False):
    return {"name": name, "description": desc,
            "inputSchema": {"type": "object", "properties": props, "required": list(required)},
            "annotations": {"readOnlyHint": read_only, "destructiveHint": destructive,
                            "openWorldHint": False}}


TOOLS = [
    _tool("reach_machines", "List the user's PCs, whether they are online, and what each lets you do.", {},
          read_only=True),
    _tool("reach_run", "Run a shell command on a PC (bash on Linux/Mac, PowerShell on Windows). "
          "Give cwd so the files there can be restored with reach_undo.",
          {"machine": MACHINE, "command": _s("The command"), "cwd": _s("Folder to run in"),
           "timeout": {"type": "integer", "description": "Seconds, default 120, max 1800"},
           "shell": _s("Optional: bash, zsh, sh, fish, powershell or cmd"), "reason": REASON},
          ["machine", "command"], destructive=True),
    _tool("reach_read_file", "Read a text file on a PC (up to 1 MB per call; use offset for more).",
          {"machine": MACHINE, "path": _s("File path; ~ is the user's home"),
           "offset": {"type": "integer", "description": "Byte to start from"}},
          ["machine", "path"], read_only=True),
    _tool("reach_list_dir", "List a folder on a PC.",
          {"machine": MACHINE, "path": _s("Folder path; ~ is the user's home")}, ["machine", "path"], read_only=True),
    _tool("reach_system_info", "Basic facts about a PC: OS, user, home folder, CPUs, free disk.",
          {"machine": MACHINE}, ["machine"], read_only=True),
    _tool("reach_write_file", "Create or replace a text file on a PC. Undoable.",
          {"machine": MACHINE, "path": _s("File path"), "content": _s("Full new content"),
           "append": {"type": "boolean", "description": "Add to the end instead of replacing"}, "reason": REASON},
          ["machine", "path", "content"]),
    _tool("reach_make_dir", "Create a folder (and missing parents) on a PC. Undoable.",
          {"machine": MACHINE, "path": _s("Folder path"), "reason": REASON}, ["machine", "path"]),
    _tool("reach_move", "Move or rename a file or folder on a PC. Undoable.",
          {"machine": MACHINE, "source": _s("From"), "destination": _s("To (an existing folder means: into it)"),
           "overwrite": {"type": "boolean"}, "reason": REASON}, ["machine", "source", "destination"]),
    _tool("reach_delete", "Delete a file or folder on a PC. It goes to Reach's trash, so it is undoable.",
          {"machine": MACHINE, "path": _s("Path"), "reason": REASON}, ["machine", "path"], destructive=True),
    _tool("reach_history", "What has been done on the user's PCs, newest first.",
          {"machine": _s("Only this PC (optional)"), "limit": {"type": "integer", "description": "Default 20"}},
          read_only=True),
    _tool("reach_undo", "Undo an earlier action by its number. Restores the files it changed.",
          {"action_id": {"type": "integer"}, "reason": REASON}, ["action_id"]),
    _tool("reach_check", "Check on an action that was waiting for the owner, and get its result.",
          {"action_id": {"type": "integer"}}, ["action_id"], read_only=True),
]

ACTION_TOOLS = {"reach_run": "run_command", "reach_read_file": "read_file", "reach_list_dir": "list_dir",
                "reach_system_info": "system_info", "reach_write_file": "write_file",
                "reach_make_dir": "make_dir", "reach_move": "move_path", "reach_delete": "delete_path"}


class HubError(Exception):
    pass


class HubClient:
    def __init__(self, hub: str, token: str):
        self.hub, self.token = hub.rstrip("/"), token

    def call(self, method: str, path: str, payload=None, timeout: float = 150):
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(self.hub + path, data=data, method=method, headers={
            "Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as exc:
            try:
                msg = json.loads(exc.read() or b"{}").get("error")
            except ValueError:
                msg = None
            raise HubError(msg or f"the hub answered {exc.code}") from exc
        except (urllib.error.URLError, OSError) as exc:
            raise HubError(f"cannot reach the Reach hub at {self.hub}: {getattr(exc, 'reason', exc)}") from exc


def _fmt_result(tool: str, res) -> str:
    if res is None:
        return "(no output)"
    if tool == "run_command":
        out = [f"exit code {res.get('exit_code')} in {res.get('seconds')}s"
               + (" (stopped: took too long)" if res.get("timed_out") else "")]
        if res.get("stdout"):
            out.append("--- output ---\n" + res["stdout"].rstrip())
        if res.get("stderr"):
            out.append("--- errors ---\n" + res["stderr"].rstrip())
        return "\n".join(out)
    if tool == "read_file":
        more = f"\n[file continues; call again with offset={res['offset'] + len(res['content'].encode())}]" \
            if res.get("truncated") else ""
        return res.get("content", "") + more
    if tool == "list_dir":
        lines = [f"{res['path']} ({res['count']} entries)"]
        for e in res["entries"]:
            name = e["name"] + ("/" if e["type"] == "dir" else "")
            lines.append(f"{name:<50} {e['size'] if e['type'] == 'file' else '':>12}  {e['modified']}")
        return "\n".join(lines)
    return json.dumps(res, indent=1, ensure_ascii=False)


def render(action: dict):
    """Turn an action from the hub into (text for the AI, is_error)."""
    aid, status, where = action["id"], action["status"], action.get("machine_name")
    tag = f"[Reach action #{aid} on {where}]"
    if status == "done":
        extra = ""
        if action.get("undoable"):
            extra = f" Undo with reach_undo(action_id={aid})."
            if action.get("undo_note"):
                extra += f" ({action['undo_note']})"
        elif action.get("undo_note"):
            extra = f" Note: {action['undo_note']}."
        return f"{_fmt_result(action['tool'], action.get('result'))}\n\n{tag}{extra}", False
    if status in ("pending", "approved", "running"):
        word = "waiting for the owner's approval" if status == "pending" else "still running"
        return (f"{tag} is {word}. Tell the user; they can approve it in the Reach page or with "
                f"`reach approve {aid}`. Then call reach_check(action_id={aid}).", False)
    if status == "denied":
        if action.get("decided_by") == "policy":
            return f"{tag} not allowed: {action.get('error')}. Ask the owner if they want to allow it.", True
        return f"{tag} the owner said no. Do not try the same thing another way; ask them what they want.", True
    if status == "expired":
        return f"{tag} nobody approved it in time, so it was not done.", True
    return f"{tag} failed: {action.get('error')}", True


class UnknownTool(Exception):
    pass


def handle_tool(client: HubClient, name: str, args: dict):
    args = dict(args or {})
    if name in ACTION_TOOLS:
        machine = args.pop("machine", "")
        reason = args.pop("reason", "")
        action = client.call("POST", "/api/actions?wait=110",
                             {"machine": machine, "tool": ACTION_TOOLS[name], "args": args, "reason": reason})
        return render(action)
    if name == "reach_machines":
        ms = client.call("GET", "/api/machines")["machines"]
        if not ms:
            return "No PCs yet. The owner adds one with `reach code` and `reach join <code>`.", False
        lines = []
        for m in ms:
            p = m["policy"]
            caps = f"; the PC itself allows only {', '.join(m['caps'])}" if m.get("caps") and len(m["caps"]) < 3 else ""
            lines.append(f"{m['name']}: {'online' if m['online'] else 'offline'}, {m.get('os') or '?'}; "
                         f"read={p['read']} write={p['write']} run={p['run']}{caps}")
        return "\n".join(lines) + "\n(allow = goes ahead, ask = waits for the owner, deny = not allowed)", False
    if name == "reach_history":
        q = f"?limit={int(args.get('limit') or 20)}"
        if args.get("machine"):
            q += "&machine=" + urllib.parse.quote(str(args["machine"]))
        rows = client.call("GET", "/api/record" + q)["actions"]
        lines = [f"#{a['id']} {a['machine_name']}: {a['tool']} {json.dumps(a['args'], ensure_ascii=False)[:160]}"
                 f" -> {a['status']}{' (undone)' if a.get('undone_by') else ''} by {a['actor']}" for a in rows]
        return "\n".join(lines) or "Nothing has been done yet.", False
    if name == "reach_undo":
        aid = int(args["action_id"])
        return render(client.call("POST", f"/api/actions/{aid}/undo?wait=110", {"reason": args.get("reason", "")}))
    if name == "reach_check":
        return render(client.call("GET", f"/api/actions/{int(args['action_id'])}?wait=60"))
    raise UnknownTool(name)


class Server:
    def __init__(self, client: HubClient, out=None):
        self.client = client
        self.out = out or sys.stdout
        self.lock = threading.Lock()
        self.pool = ThreadPoolExecutor(max_workers=8)

    def send(self, msg: dict) -> None:
        line = json.dumps(msg, ensure_ascii=False)
        with self.lock:
            self.out.write(line + "\n")
            self.out.flush()

    def respond(self, mid, result=None, error=None) -> None:
        msg = {"jsonrpc": "2.0", "id": mid}
        msg.update({"error": error} if error else {"result": result})
        self.send(msg)

    def handle(self, msg: dict) -> None:
        method, mid = msg.get("method"), msg.get("id")
        if mid is None:
            return  # a notification; nothing to answer
        if method == "initialize":
            wanted = (msg.get("params") or {}).get("protocolVersion")
            self.respond(mid, {"protocolVersion": wanted if wanted in PROTOCOLS else PROTOCOLS[0],
                               "capabilities": {"tools": {"listChanged": False}},
                               "serverInfo": {"name": "reach", "version": __version__},
                               "instructions": INSTRUCTIONS})
        elif method == "ping":
            self.respond(mid, {})
        elif method == "tools/list":
            self.respond(mid, {"tools": TOOLS})
        elif method == "tools/call":
            self.pool.submit(self._call, mid, msg.get("params") or {})
        else:
            self.respond(mid, error={"code": -32601, "message": f"unknown method {method}"})

    def _call(self, mid, params: dict) -> None:
        name = params.get("name")
        try:
            text, is_error = handle_tool(self.client, name, params.get("arguments") or {})
        except UnknownTool:
            self.respond(mid, error={"code": -32602, "message": f"unknown tool {name}"})
            return
        except KeyError as exc:
            text, is_error = f"Reach: missing argument {exc}", True
        except Exception as exc:  # noqa: BLE001 - the AI app must always get an answer
            text, is_error = f"Reach: {exc or type(exc).__name__}", True
        self.respond(mid, {"content": [{"type": "text", "text": text}], "isError": is_error})

    def serve(self, stream=None) -> None:
        for raw in stream or sys.stdin:
            raw = raw.strip()
            if not raw:
                continue
            try:
                msg = json.loads(raw)
            except ValueError:
                self.respond(None, error={"code": -32700, "message": "bad JSON"})
                continue
            for one in msg if isinstance(msg, list) else [msg]:
                if isinstance(one, dict):
                    self.handle(one)
        self.pool.shutdown(wait=True)


def main(hub: str | None = None, token: str | None = None) -> int:
    hub = hub or os.environ.get("REACH_HUB", "http://127.0.0.1:7420")
    token = token or os.environ.get("REACH_TOKEN", "")
    if not token:
        print("reach mcp: set REACH_TOKEN (make one with `reach connect`)", file=sys.stderr)
        return 2
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stdin.reconfigure(encoding="utf-8")
    Server(HubClient(hub, token)).serve()
    return 0
