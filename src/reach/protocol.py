"""Shared vocabulary between the hub, the agents and the AI connector."""

# Every tool belongs to one risk class. A machine's policy says, per class,
# whether the AI may go ahead, must ask the owner first, or may not at all.
TOOLS = {
    "system_info": "read",
    "list_dir": "read",
    "read_file": "read",
    "write_file": "write",
    "make_dir": "write",
    "move_path": "write",
    "delete_path": "write",
    "undo": "write",
    "run_command": "run",
}

CLASSES = ("read", "write", "run")
DECISIONS = ("allow", "ask", "deny")
DEFAULT_POLICY = {"read": "allow", "write": "ask", "run": "ask"}

# Action lifecycle. "pending" waits for the owner; the last four are final.
ACTIVE_STATES = ("pending", "approved", "running")
FINAL_STATES = ("done", "failed", "denied", "expired")

APPROVAL_TTL = 600          # seconds a request waits for the owner
DEFAULT_TIMEOUT = 120       # run_command default, seconds
MAX_TIMEOUT = 1800
MAX_OUTPUT = 64 * 1024      # per stream, bytes returned from a command
MAX_READ = 1024 * 1024      # read_file cap, bytes
PREVIEW = 2000              # characters of large arguments kept on the record


# How a request reads to a person: "claude-code wants to <words> on laptop".
ASK_WORDS = {
    "run_command": "run a command", "write_file": "write a file", "make_dir": "make a folder",
    "move_path": "move something", "delete_path": "delete something", "undo": "undo an earlier action",
    "read_file": "read a file", "list_dir": "list a folder", "system_info": "look at system info",
}


def describe_target(tool: str, args: dict) -> str:
    """The one thing a person needs to see about a request: the command or the path."""
    args = args or {}
    if tool == "run_command":
        return str(args.get("command", "")) + (f"  (in {args['cwd']})" if args.get("cwd") else "")
    if tool == "move_path":
        return f"{args.get('source')} -> {args.get('destination')}"
    if tool == "undo":
        return f"#{args.get('action')}"
    return str(args.get("path", ""))


# The arguments each tool takes, and their types. Anything else is refused at the hub.
ARGS = {
    "system_info": {},
    "list_dir": {"path": str, "limit": int},
    "read_file": {"path": str, "offset": int},
    "write_file": {"path": str, "content": str, "append": bool},
    "make_dir": {"path": str},
    "move_path": {"source": str, "destination": str, "overwrite": bool},
    "delete_path": {"path": str},
    "run_command": {"command": str, "cwd": str, "timeout": int, "shell": str, "snapshot": bool},
}
SHELLS = ("bash", "zsh", "sh", "fish", "powershell", "cmd")


def check_args(tool: str, args: dict) -> None:
    """Raise ValueError unless `args` are exactly what `tool` takes."""
    spec = ARGS[tool]
    for key, value in args.items():
        if key not in spec:
            raise ValueError(f"{tool} does not take '{key}'; it takes {', '.join(spec) or 'nothing'}")
        want = spec[key]
        if value is None:
            continue
        if want is int and (isinstance(value, bool) or not isinstance(value, int)):
            raise ValueError(f"'{key}' must be a whole number")
        if want is not int and not isinstance(value, want):
            raise ValueError(f"'{key}' must be {'true or false' if want is bool else 'text'}")
    if tool == "run_command" and args.get("shell") not in (None, *SHELLS):
        raise ValueError(f"shell must be one of {', '.join(SHELLS)}")


def risk_of(tool: str) -> str:
    if tool not in TOOLS:
        raise ValueError(f"unknown tool: {tool}")
    return TOOLS[tool]


def valid_policy(policy: dict) -> dict:
    out = dict(DEFAULT_POLICY)
    for key, value in (policy or {}).items():
        if key not in CLASSES or value not in DECISIONS:
            raise ValueError(f"bad policy entry {key}={value}")
        out[key] = value
    return out


def preview_args(args: dict) -> dict:
    """A copy of tool arguments that is safe to keep on the record."""
    out = {}
    for key, value in (args or {}).items():
        if isinstance(value, str) and len(value) > PREVIEW:
            out[key] = value[:PREVIEW] + f"... [{len(value)} characters]"
        else:
            out[key] = value
    return out
