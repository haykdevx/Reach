"""The hub: PCs connect to it, AI apps send it requests, the owner approves and reads the record."""
import asyncio
import json
import logging
import os
import time
from pathlib import Path

import aiohttp
from aiohttp import WSMsgType, web

from ..paths import write_private
from ..protocol import (ACTIVE_STATES, APPROVAL_TTL, ASK_WORDS, DEFAULT_TIMEOUT, MAX_TIMEOUT, describe_target,
                        preview_args, risk_of)
from .store import Store

log = logging.getLogger("reach.hub")
ERR_TIMEOUT = "the PC did not answer in time"
ERR_GONE = "the PC went offline while working on it"
ERR_RESTART = "the hub restarted before it finished"
LATE_OK = (ERR_TIMEOUT, ERR_GONE, ERR_RESTART)  # a result that still arrives later replaces these
WEB = Path(__file__).resolve().parent.parent / "web"
STATIC = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "application/javascript"),
          "/app.css": ("app.css", "text/css"), "/mark.svg": ("mark.svg", "image/svg+xml")}
STORE, HUB, DATA = web.AppKey("store", Store), web.AppKey("hub", object), web.AppKey("data", Path)
WHO = web.RequestKey("who", dict) if hasattr(web, "RequestKey") else "who"


class Hub:
    def __init__(self, store: Store, public_url: str = "", notify_url: str = "", notify_details: bool = False):
        self.store = store
        self.public_url = public_url.rstrip("/")
        self.notify_url = notify_url
        self.notify_details = notify_details
        self.agents: dict[str, dict] = {}        # machine id -> {"ws", "hello", "jobs": {action id: future}}
        self.args: dict[int, dict] = {}           # full arguments of actions not yet sent
        self.changed = asyncio.Condition()
        self.tasks: set = set()

    # ---- lifecycle of one action ----------------------------------------
    async def _notify(self) -> None:
        async with self.changed:
            self.changed.notify_all()

    async def wait_final(self, aid: int, timeout: float) -> dict:
        def done():
            a = self.store.get_action(aid)
            return a is None or a["status"] not in ACTIVE_STATES
        try:
            async with self.changed:
                await asyncio.wait_for(self.changed.wait_for(done), timeout)
        except asyncio.TimeoutError:
            pass
        return self.store.get_action(aid)

    def request(self, machine: dict, actor: dict, tool: str, args: dict, reason: str, undo_of=None) -> int:
        risk = risk_of(tool)
        decision = "allow" if actor["role"] == "owner" else machine["policy"].get(risk, "ask")
        status = {"allow": "approved", "ask": "pending", "deny": "denied"}[decision]
        aid = self.store.create_action(machine, actor, tool, preview_args(args), reason, risk, decision,
                                       status, undo_of=undo_of)
        if decision == "deny":
            self.store.update_action(aid, decided_by="policy", decided_at=time.time(), finished=time.time(),
                                     error=f"{risk} actions are switched off for {machine['name']}")
            return aid
        if decision == "allow":
            self.store.update_action(aid, decided_by="owner" if actor["role"] == "owner" else "policy",
                                     decided_at=time.time())
        self.args[aid] = args
        self._spawn(self._run(aid, machine["id"], tool))
        return aid

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _announce(self, aid: int) -> None:
        """Tell the owner's phone that something waits (ntfy or any URL that takes a POST)."""
        if not self.notify_url:
            return
        a = self.store.get_action(aid)
        text = f"{a['actor']} wants to {ASK_WORDS.get(a['tool'], a['tool'])} on {a['machine_name']} (#{aid})."
        if self.notify_details:
            target = describe_target(a["tool"], a["args"])
            if target:
                text += f"\n{target[:300]}"
            if a.get("reason"):
                text += f"\nWhy: {a['reason'][:200]}"
        headers = {"Title": "Reach: approval needed", "Tags": "raised_hand", "Priority": "high"}
        if self.public_url:
            headers["Click"] = self.public_url + "/"
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
                async with session.post(self.notify_url, data=text.encode("utf-8"), headers=headers) as resp:
                    if resp.status >= 300:
                        log.warning("The notification service answered %s", resp.status)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            log.warning("Could not send the notification: %s", exc or type(exc).__name__)

    async def _run(self, aid: int, mid: str, tool: str) -> None:
        try:
            if self.store.get_action(aid)["status"] == "pending":
                log.info("Action #%s waits for the owner", aid)
                self._spawn(self._announce(aid))
                await self._notify()
                action = await self.wait_decision(aid, APPROVAL_TTL)
                if action["status"] == "pending":
                    self.store.update_action(aid, status="expired", finished=time.time(),
                                             error="nobody approved it in time")
                    return
                if action["status"] != "approved":
                    return
            await self._dispatch(aid, mid, tool)
        except Exception as exc:  # noqa: BLE001 - an action must always end in a final state
            log.exception("Action #%s crashed", aid)
            self.store.update_action(aid, status="failed", error=f"hub error: {exc}", finished=time.time())
        finally:
            self.args.pop(aid, None)
            await self._notify()

    async def wait_decision(self, aid: int, timeout: float) -> dict:
        def decided():
            return self.store.get_action(aid)["status"] != "pending"
        try:
            async with self.changed:
                await asyncio.wait_for(self.changed.wait_for(decided), timeout)
        except asyncio.TimeoutError:
            pass
        return self.store.get_action(aid)

    async def _dispatch(self, aid: int, mid: str, tool: str) -> None:
        conn = self.agents.get(mid)
        if not conn:
            self.store.update_action(aid, status="failed", error="that PC is offline", finished=time.time())
            return
        args = self.args.get(aid, {})
        fut = asyncio.get_running_loop().create_future()
        conn["jobs"][aid] = fut
        self.store.update_action(aid, status="running")
        await self._notify()
        # The PC's own limit for the command, plus time for its snapshot and the reply.
        timeout = (min(float(args.get("timeout") or DEFAULT_TIMEOUT), MAX_TIMEOUT) + 300
                   if tool == "run_command" else 300)
        try:
            await conn["ws"].send_json({"type": "job", "id": aid, "tool": tool, "args": args})
            res = await asyncio.wait_for(fut, timeout)
        except (asyncio.TimeoutError, ConnectionError, RuntimeError) as exc:
            self.store.update_action(aid, status="failed", finished=time.time(),
                                     error=ERR_TIMEOUT if isinstance(exc, asyncio.TimeoutError) else ERR_GONE)
            return
        finally:
            conn["jobs"].pop(aid, None)
        self._finish(aid, tool, args, res)

    def _finish(self, aid: int, tool: str, args: dict, res: dict) -> None:
        if res.get("ok"):
            self.store.update_action(aid, status="done", result=res.get("result"), finished=time.time(),
                                     undoable=1 if res.get("undoable") else 0, undo_note=res.get("undo_note") or "")
            if tool == "undo" and not (res.get("result") or {}).get("problems"):
                self.store.update_action(int(args["action"]), undone_by=aid, undoable=0)
        else:
            self.store.update_action(aid, status="failed", error=str(res.get("error"))[:2000], finished=time.time())

    async def decide(self, aid: int, approve: bool, who: str) -> dict | None:
        action = self.store.get_action(aid)
        if not action or action["status"] != "pending":
            return action
        self.store.update_action(aid, status="approved" if approve else "denied", decided_by=who,
                                 decided_at=time.time(), **({} if approve else {"finished": time.time()}))
        await self._notify()
        return self.store.get_action(aid)

    # ---- agents ----------------------------------------------------------
    async def agent_socket(self, request: web.Request) -> web.StreamResponse:
        secret = _bearer(request)
        machine = self.store.machine_by_secret(secret) if secret else None
        if not machine:
            return web.json_response({"error": "unknown PC"}, status=401)
        ws = web.WebSocketResponse(heartbeat=25, max_msg_size=32 * 1024 * 1024)
        await ws.prepare(request)
        mid = machine["id"]
        old = self.agents.get(mid)
        if old:
            await old["ws"].close()
        conn = {"ws": ws, "hello": {}, "jobs": {}, "since": time.time()}
        self.agents[mid] = conn
        self.store.touch(mid)
        log.info("%s connected", machine["name"])
        await self._notify()
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                data = json.loads(msg.data)
                if data.get("type") == "hello":
                    conn["hello"] = {k: data.get(k) for k in ("version", "caps", "roots", "hostname", "os")}
                elif data.get("type") == "result":
                    fut = conn["jobs"].get(data.get("id"))
                    if fut and not fut.done():
                        fut.set_result(data)
                    else:
                        await self._late(mid, data)
                self.store.touch(mid)
        finally:
            if self.agents.get(mid) is conn:
                del self.agents[mid]
            for fut in conn["jobs"].values():
                if not fut.done():
                    fut.set_exception(ConnectionError("PC disconnected"))
            log.info("%s disconnected", machine["name"])
            await self._notify()
        return ws

    async def _late(self, mid: str, data: dict) -> None:
        """A result for an action the hub had given up on: the change did happen, so record it."""
        try:
            action = self.store.get_action(int(data.get("id")))
        except (TypeError, ValueError):
            return
        if action and action["machine_id"] == mid and action["status"] == "failed" and action["error"] in LATE_OK:
            log.info("Late result for #%s recorded", action["id"])
            self.store.update_action(action["id"], error=None)
            self._finish(action["id"], action["tool"], action["args"], data)
            await self._notify()

    def machine_view(self, m: dict) -> dict:
        conn = self.agents.get(m["id"])
        hello = conn["hello"] if conn else {}
        return {**m, "online": conn is not None, "caps": hello.get("caps"), "roots": hello.get("roots"),
                "agent_version": hello.get("version")}


def _bearer(request: web.Request) -> str:
    auth = request.headers.get("Authorization", "")
    return auth[7:].strip() if auth.lower().startswith("bearer ") else ""


@web.middleware
async def guard(request: web.Request, handler):
    """Who is calling: an owner, an AI app, or nobody. Plus safe browser headers."""
    path = request.path
    if path.startswith("/api/") and path not in ("/api/join", "/api/health"):
        who = request.app[STORE].check_token(_bearer(request))
        if not who:
            return web.json_response({"error": "sign in with a Reach token"}, status=401)
        request[WHO] = who
    try:
        resp = await handler(request)
    except web.HTTPException as exc:
        _secure_headers(exc, path)
        raise
    _secure_headers(resp, path)
    return resp


def _secure_headers(resp, path: str) -> None:
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    if not path.startswith("/ws/"):
        resp.headers.setdefault("Content-Security-Policy",
                                "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'")


def owner_only(request: web.Request) -> None:
    if request[WHO]["role"] != "owner":
        raise web.HTTPForbidden(text=json.dumps({"error": "only the owner can do that"}),
                                content_type="application/json")


async def body(request: web.Request) -> dict:
    try:
        data = await request.json()
    except (ValueError, UnicodeDecodeError):
        raise web.HTTPBadRequest(text=json.dumps({"error": "send JSON"}), content_type="application/json")
    if not isinstance(data, dict):
        raise web.HTTPBadRequest(text=json.dumps({"error": "send a JSON object"}), content_type="application/json")
    return data


def err(message: str, status: int = 400) -> web.Response:
    return web.json_response({"error": message}, status=status)


def make_app(data_dir: Path, public_url: str = "", notify_url: str = "",
             notify_details: bool = False) -> web.Application:
    from . import routes  # noqa: PLC0415 - routes import this module

    data_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(data_dir, 0o700)  # the record and the owner token are nobody else's business
    store = Store(data_dir / "hub.db")
    app = web.Application(middlewares=[guard], client_max_size=16 * 1024 * 1024)
    hub = Hub(store, public_url, notify_url, notify_details)
    app[STORE] = store
    app[HUB] = hub
    app[DATA] = data_dir
    if not store.has_owner():
        _, token = store.create_token("owner", "owner")
        write_private(data_dir / "owner-token", token)
    for route, (name, ctype) in STATIC.items():
        app.router.add_get(route, _static(name, ctype))
    app.router.add_get("/ws/agent", hub.agent_socket)
    routes.add(app)
    return app


def _static(name: str, ctype: str):
    async def handler(request):
        return web.Response(body=(WEB / name).read_bytes(), content_type=ctype,
                            headers={"Cache-Control": "no-cache"})
    return handler

