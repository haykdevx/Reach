"""The `reach` command."""
import argparse
import asyncio
import json
import logging
import os
import platform
import socket
import sys
import time
import urllib.parse
from pathlib import Path

from . import __version__
from .connector import HubClient, HubError
from .paths import data_dir, write_private

DEFAULT_PORT = 7420


def hub_dir() -> Path:
    return data_dir() / "hub"


def owner_client(args) -> HubClient:
    """The owner's own connection to the hub on this PC."""
    info_file = hub_dir() / "hub.json"
    info = json.loads(info_file.read_text()) if info_file.exists() else {}
    hub = getattr(args, "hub", None) or os.environ.get("REACH_HUB") or info.get("local_url") \
        or f"http://127.0.0.1:{DEFAULT_PORT}"
    token = os.environ.get("REACH_OWNER_TOKEN")
    token_file = hub_dir() / "owner-token"
    if not token and token_file.exists():
        token = token_file.read_text().strip()
    if not token:
        sys.exit("No hub on this PC yet. Start one with: reach up")
    return HubClient(hub, token)


# ---- hub ----------------------------------------------------------------
async def _serve(args) -> None:
    from aiohttp import web

    from .agent.client import Agent
    from .hub.server import STORE, make_app

    folder = hub_dir()
    notify = args.notify or os.environ.get("REACH_NOTIFY", "")
    app = make_app(folder, public_url=args.url or "", notify_url=notify, notify_details=args.notify_details)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, args.host, args.port).start()
    local_url = f"http://127.0.0.1:{args.port}" if args.host in ("0.0.0.0", "::", "127.0.0.1") \
        else f"http://{args.host}:{args.port}"
    write_private(folder / "hub.json", json.dumps({"local_url": local_url, "public_url": args.url or ""}))
    owner = (folder / "owner-token").read_text().strip()

    tasks = []
    if not args.no_agent:
        cfg_file = folder / "local-agent.json"
        if cfg_file.exists():
            cfg = json.loads(cfg_file.read_text())
        else:
            made = app[STORE].add_machine(socket.gethostname(), socket.gethostname(),
                                          f"{platform.system()} {platform.release()}")
            cfg = {"machine_id": made["machine_id"], "name": made["name"], "secret": made["secret"],
                   "caps": ["read", "write", "run"], "roots": []}
            write_private(cfg_file, json.dumps(cfg, indent=2))
        app[STORE].mark_hub_pc(cfg["machine_id"])
        cfg["hub"] = local_url
        tasks.append(asyncio.create_task(Agent(cfg, data_dir() / "agent-local").run_forever()))

    print(f"\n  Reach {__version__} is running.\n")
    print(f"  Open:  {local_url}/#owner={owner}")
    print("         (this link signs you in; keep it to yourself)\n")
    if notify:
        print(f"  Requests that wait for you are sent to {notify.split('?')[0]}")
    if not args.no_agent:
        print("  This PC is connected. Add another PC with:  reach code")
    print("  Connect an AI app with:                      reach connect claude-code\n")
    if args.host not in ("127.0.0.1", "localhost", "::1") and not (args.url or "").startswith("https://"):
        print("  Warning: the hub is reachable from the network over plain http. Put it behind https\n"
              "  (a reverse proxy, Tailscale or a VPN) before using it over the internet.\n")
    sys.stdout.flush()
    try:
        await asyncio.Event().wait()
    finally:
        for t in tasks:
            t.cancel()
        await runner.cleanup()


def cmd_up(args) -> int:
    try:
        asyncio.run(_serve(args))
    except KeyboardInterrupt:
        print("\nReach stopped.")
    return 0


def cmd_code(args) -> int:
    client = owner_client(args)
    payload = {"minutes": args.minutes}
    if args.url:
        payload["url"] = args.url
    data = client.call("POST", "/api/codes", payload)
    print(f"\nSetup code (works once, for {args.minutes} minutes):\n\n  {data['code']}\n")
    print("On the other PC, install Reach and run:\n")
    print(f"  reach join {data['code']}\n")
    if data.get("local_only"):
        print("Note: this code points at 127.0.0.1, which only works on this PC. Start the hub with\n"
              "--host 0.0.0.0 --url http(s)://<address other PCs can reach>, or pass --url here.\n")
    return 0


# ---- agent --------------------------------------------------------------
def cmd_join(args) -> int:
    from .agent.client import ALL_CAPS, join

    caps = ("read",) if args.read_only else tuple(c for c in ALL_CAPS if not (c == "run" and args.no_commands))
    roots = [str(Path(r).expanduser().resolve()) for r in args.only or []]
    try:
        cfg = asyncio.run(join(args.code, name=args.name, caps=caps, roots=roots))
    except (ValueError, RuntimeError, OSError) as exc:
        print(f"Could not join: {exc}", file=sys.stderr)
        return 1
    print(f"Joined as '{cfg['name']}'. This PC allows: {', '.join(caps)}"
          + (f"; only inside {', '.join(roots)}" if roots else ""))
    if args.no_start:
        print("Start it any time with: reach agent")
        return 0
    return cmd_agent(args)


def cmd_agent(args) -> int:
    from .agent.client import Agent, load_config

    cfg = load_config()
    if not cfg:
        print("This PC has not joined a hub yet. Run: reach join <setup code>", file=sys.stderr)
        return 1
    try:
        asyncio.run(Agent(cfg).run_forever())
    except KeyboardInterrupt:
        print("\nAgent stopped.")
    return 0


# ---- owner tools --------------------------------------------------------
def cmd_connect(args) -> int:
    client = owner_client(args)
    data = client.call("POST", "/api/apps", {"name": args.name})
    hub = client.hub
    tok = data["token"]
    print(f"\nAI app '{args.name}' can now use Reach. Its token (shown once):\n\n  {tok}\n")
    print("Claude Code:\n")
    print(f"  claude mcp add reach --scope user -e REACH_HUB={hub} -e REACH_TOKEN={tok} -- reach mcp\n")
    print("Claude Desktop, Cursor and other MCP apps (add to their MCP servers config):\n")
    print(json.dumps({"mcpServers": {"reach": {"command": "reach", "args": ["mcp"],
                                               "env": {"REACH_HUB": hub, "REACH_TOKEN": tok}}}}, indent=2))
    print("\nIt can ask; you decide. Approve requests in the Reach page or with `reach approve <id>`.")
    return 0


def _line(a: dict) -> str:
    when = time.strftime("%m-%d %H:%M", time.localtime(a["ts"]))
    what = json.dumps(a["args"], ensure_ascii=False)
    what = what if len(what) < 90 else what[:87] + "..."
    flags = " (undone)" if a.get("undone_by") else " [undoable]" if a.get("undoable") else ""
    return f"#{a['id']:<5} {when}  {a['machine_name']:<14} {a['status']:<8} {a['actor']:<12} {a['tool']} {what}{flags}"


def cmd_record(args) -> int:
    q = {"limit": args.n}
    if args.machine:
        q["machine"] = args.machine
    if args.status:
        q["status"] = args.status
    rows = owner_client(args).call("GET", "/api/record?" + urllib.parse.urlencode(q))["actions"]
    for a in reversed(rows):
        print(_line(a))
        if a.get("full_args") is not None and a["full_args"] != a["args"]:
            print(f"        in full: {json.dumps(a['full_args'], ensure_ascii=False)}")
        if a.get("reason"):
            print(f"        why: {a['reason']}")
    if not rows:
        print("Nothing yet.")
    return 0


def cmd_pending(args) -> int:
    args.status, args.n, args.machine = "pending", 100, None
    return cmd_record(args)


def _decide(args, verb: str) -> int:
    a = owner_client(args).call("POST", f"/api/actions/{args.id}/{verb}", {})
    print(_line(a))
    return 0


def cmd_undo(args) -> int:
    a = owner_client(args).call("POST", f"/api/actions/{args.id}/undo?wait=110", {})
    print(_line(a))
    if a.get("error"):
        print(f"  {a['error']}")
    return 0 if a["status"] == "done" else 1


def cmd_machines(args) -> int:
    for m in owner_client(args).call("GET", "/api/machines")["machines"]:
        p = m["policy"]
        print(f"{m['name']:<16} {'online ' if m['online'] else 'offline'}  {m.get('os') or '':<24} "
              f"read={p['read']} write={p['write']} run={p['run']}")
    return 0


def cmd_policy(args) -> int:
    change = {}
    for item in args.rules:
        key, _, value = item.partition("=")
        change[key] = value
    res = owner_client(args).call("PUT", f"/api/machines/{urllib.parse.quote(args.machine)}/policy", change)
    print(f"{args.machine}: " + " ".join(f"{k}={v}" for k, v in res["policy"].items()))
    return 0


def cmd_open(args) -> int:
    import webbrowser

    client = owner_client(args)
    link = f"{client.hub}/#owner={client.token}"
    print(f"{link}\n(this link signs you in; keep it to yourself)")
    if not args.print_only:
        webbrowser.open(link)
    return 0


def cmd_service(args) -> int:
    from . import service

    try:
        if args.action == "install":
            extra = [a for a in (args.extra or []) if a != "--"]
            return service.install(args.kind, extra, dry_run=args.dry_run)
        return service.remove(args.kind)
    except ValueError as exc:
        print(f"reach: {exc}", file=sys.stderr)
        return 1


def cmd_rotate_owner(args) -> int:
    client = owner_client(args)
    data = client.call("POST", "/api/owner/rotate", {})
    print("The old owner token no longer works. The new one is saved for this PC's `reach` commands.")
    print(f"Sign in to the page again with:  {client.hub}/#owner={data['token']}")
    return 0


def cmd_mcp(args) -> int:
    from .connector import main as mcp_main
    return mcp_main(args.hub, None)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="reach", description="Let any AI work across all your computers, safely.")
    p.add_argument("--version", action="version", version=f"reach {__version__}")
    p.add_argument("--log-file", metavar="FILE", help="also write the log to this file (kept small, rotated)")
    sub = p.add_subparsers(dest="cmd", required=True)

    for name, helptext in (("up", "start the hub and connect this PC"), ("hub", "start only the hub")):
        s = sub.add_parser(name, help=helptext)
        s.add_argument("--host", default="127.0.0.1", help="address to listen on (0.0.0.0 for the network)")
        s.add_argument("--port", type=int, default=DEFAULT_PORT)
        s.add_argument("--url", help="address other PCs use to reach this hub, put into setup codes")
        s.add_argument("--notify", metavar="URL",
                       help="POST a note here when something waits for you, e.g. https://ntfy.sh/<long-random-topic>")
        s.add_argument("--notify-details", action="store_true",
                       help="include the command or path in notifications (off by default: they leave this PC)")
        s.set_defaults(func=cmd_up, no_agent=name == "hub")

    s = sub.add_parser("code", help="make a one-time setup code for another PC")
    s.add_argument("--url", help="hub address the other PC should use")
    s.add_argument("--minutes", type=int, default=60)
    s.set_defaults(func=cmd_code)

    s = sub.add_parser("join", help="connect this PC to a hub with a setup code")
    s.add_argument("code")
    s.add_argument("--name", help="what to call this PC (default: its hostname)")
    s.add_argument("--read-only", action="store_true", help="this PC only lets the AI look, never change")
    s.add_argument("--no-commands", action="store_true", help="this PC never runs commands")
    s.add_argument("--only", nargs="+", metavar="FOLDER", help="limit file access to these folders")
    s.add_argument("--no-start", action="store_true", help="join but do not start the agent now")
    s.set_defaults(func=cmd_join)

    sub.add_parser("agent", help="run this PC's agent (after join)").set_defaults(func=cmd_agent)

    s = sub.add_parser("connect", help="let an AI app (Claude Code, Cursor, ...) use Reach")
    s.add_argument("name", nargs="?", default="claude-code")
    s.set_defaults(func=cmd_connect)

    s = sub.add_parser("mcp", help="MCP server for AI apps (they start this themselves)")
    s.add_argument("--hub", help="hub address (default: $REACH_HUB)")
    s.set_defaults(func=cmd_mcp)

    s = sub.add_parser("record", help="what has been done, oldest first")
    s.add_argument("-n", type=int, default=30)
    s.add_argument("--machine")
    s.add_argument("--status")
    s.set_defaults(func=cmd_record)

    sub.add_parser("pending", help="requests waiting for you").set_defaults(func=cmd_pending)
    for verb in ("approve", "deny"):
        s = sub.add_parser(verb, help=f"{verb} a waiting request")
        s.add_argument("id", type=int)
        s.set_defaults(func=lambda a, v=verb: _decide(a, v))
    s = sub.add_parser("undo", help="undo an action by its number")
    s.add_argument("id", type=int)
    s.set_defaults(func=cmd_undo)

    s = sub.add_parser("open", help="open the control page (prints the sign-in link)")
    s.add_argument("--print-only", action="store_true", help="only print the link")
    s.set_defaults(func=cmd_open)

    s = sub.add_parser("service", help="start the hub or this PC's agent at login (no admin rights)")
    s.add_argument("action", choices=["install", "remove"])
    s.add_argument("kind", choices=["agent", "hub"])
    s.add_argument("--dry-run", action="store_true", help="show what would change, change nothing")
    s.add_argument("extra", nargs="*", help="after --: options for the hub, e.g. -- --host 0.0.0.0")
    s.set_defaults(func=cmd_service)

    sub.add_parser("rotate-owner", help="replace the owner token (the old one stops working)").set_defaults(
        func=cmd_rotate_owner)
    sub.add_parser("machines", help="list connected PCs").set_defaults(func=cmd_machines)
    s = sub.add_parser("policy", help="what the AI may do on a PC, e.g. reach policy laptop run=deny")
    s.add_argument("machine")
    s.add_argument("rules", nargs="+", metavar="CLASS=DECISION", help="read|write|run = allow|ask|deny")
    s.set_defaults(func=cmd_policy)
    return p


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s", datefmt="%H:%M:%S",
                        stream=sys.stderr)
    args = build_parser().parse_args(argv)
    if args.log_file:
        from logging.handlers import RotatingFileHandler

        Path(args.log_file).parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(args.log_file, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(name)s: %(message)s"))
        logging.getLogger().addHandler(handler)
    if args.cmd == "mcp":
        logging.getLogger().setLevel(logging.WARNING)
    try:
        return args.func(args) or 0
    except HubError as exc:
        print(f"reach: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
