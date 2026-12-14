"""The hub's HTTP API. Owners and AI apps sign in with a bearer token."""
import time

from aiohttp import web

from .. import __version__, setupcode
from ..protocol import TOOLS, check_args
from ..paths import write_private
from .server import DATA, HUB, STORE, WHO, body, err, owner_only

CODE_TTL_MINUTES = 60


def add(app: web.Application) -> None:
    r = app.router
    r.add_get("/api/health", health)
    r.add_post("/api/join", join)
    r.add_get("/api/me", me)
    r.add_get("/api/machines", machines)
    r.add_put("/api/machines/{mid}/policy", set_policy)
    r.add_delete("/api/machines/{mid}", remove_machine)
    r.add_post("/api/actions", create_action)
    r.add_get("/api/actions/{aid}", get_action)
    r.add_post("/api/actions/{aid}/approve", approve)
    r.add_post("/api/actions/{aid}/deny", deny)
    r.add_post("/api/actions/{aid}/undo", undo)
    r.add_get("/api/record", record)
    r.add_post("/api/codes", new_code)
    r.add_post("/api/owner/rotate", rotate_owner)
    r.add_get("/api/apps", list_apps)
    r.add_post("/api/apps", new_app)
    r.add_delete("/api/apps/{tid}", remove_app)


def _wait(request: web.Request, default: float) -> float:
    try:
        return max(0.0, min(float(request.query.get("wait", default)), 120.0))
    except ValueError:
        return default


def _aid(request: web.Request) -> int:
    try:
        return int(request.match_info["aid"])
    except ValueError:
        raise web.HTTPNotFound()


async def health(request):
    return web.json_response({"ok": True, "version": __version__})


async def join(request):
    data = await body(request)
    store = request.app[STORE]
    if not isinstance(data.get("token"), str) or not store.use_join_token(data["token"]):
        return err("this setup code is wrong, used already, or expired; make a new one", 403)
    made = store.add_machine(str(data.get("name") or ""), str(data.get("hostname") or ""), str(data.get("os") or ""))
    return web.json_response(made)


async def me(request):
    return web.json_response({**request[WHO], "version": __version__})


async def machines(request):
    hub = request.app[HUB]
    return web.json_response({"machines": [hub.machine_view(m) for m in request.app[STORE].list_machines()]})


def _machine_or_404(request, key):
    m = request.app[STORE].find_machine(key)
    if not m:
        raise web.HTTPNotFound(text='{"error": "no such PC"}', content_type="application/json")
    return m


async def set_policy(request):
    owner_only(request)
    m = _machine_or_404(request, request.match_info["mid"])
    data = await body(request)
    try:
        policy = request.app[STORE].set_policy(m["id"], {**m["policy"], **data})
    except ValueError as exc:
        return err(str(exc))
    return web.json_response({"policy": policy})


async def remove_machine(request):
    owner_only(request)
    m = _machine_or_404(request, request.match_info["mid"])
    request.app[STORE].remove_machine(m["id"])
    conn = request.app[HUB].agents.get(m["id"])
    if conn:
        await conn["ws"].close()
    return web.json_response({"removed": m["name"]})


async def create_action(request):
    data = await body(request)
    tool, args = data.get("tool"), data.get("args") or {}
    if tool not in TOOLS or tool == "undo":
        return err(f"unknown tool; use one of {', '.join(t for t in sorted(TOOLS) if t != 'undo')}")
    if not isinstance(args, dict):
        return err("args must be an object")
    try:
        check_args(tool, args)
    except ValueError as exc:
        return err(str(exc))
    m = _machine_or_404(request, str(data.get("machine") or ""))
    hub = request.app[HUB]
    aid = hub.request(m, request[WHO], tool, args, str(data.get("reason") or ""))
    return web.json_response(await hub.wait_final(aid, _wait(request, 60)))


def _with_full_args(request, action: dict) -> dict:
    """The owner decides on what will really run, not on the shortened copy kept on the record."""
    if action and request[WHO]["role"] == "owner" and action["status"] == "pending":
        full = request.app[HUB].args.get(action["id"])
        if full is not None:
            action = {**action, "full_args": full}
    return action


async def get_action(request):
    action = await request.app[HUB].wait_final(_aid(request), _wait(request, 0))
    if not action:
        return err("no such action", 404)
    return web.json_response(_with_full_args(request, action))


async def _decide(request, approve: bool):
    owner_only(request)
    action = await request.app[HUB].decide(_aid(request), approve, request[WHO]["name"])
    if not action:
        return err("no such action", 404)
    return web.json_response(action)


async def approve(request):
    return await _decide(request, True)


async def deny(request):
    return await _decide(request, False)


async def undo(request):
    store, hub = request.app[STORE], request.app[HUB]
    data = await body(request) if request.can_read_body else {}
    # From here to hub.request nothing waits, so two undos of the same action cannot both pass.
    target = store.get_action(_aid(request))
    if not target:
        return err("no such action", 404)
    if target["undone_by"]:
        return err(f"action #{target['id']} was already undone by #{target['undone_by']}", 409)
    if not target["undoable"]:
        return err(f"action #{target['id']} cannot be undone"
                   + (f": {target['undo_note']}" if target.get("undo_note") else ""), 409)
    if store.undo_in_flight(target["id"]):
        return err("an undo for that action is already on its way", 409)
    m = store.find_machine(target["machine_id"])
    if not m:
        return err("that PC is no longer connected to this hub", 409)
    aid = hub.request(m, request[WHO], "undo", {"action": target["id"]},
                      str(data.get("reason") or ""), undo_of=target["id"])
    return web.json_response(await hub.wait_final(aid, _wait(request, 60)))


async def record(request):
    q = request.query
    store = request.app[STORE]
    mid = None
    if q.get("machine"):
        mid = _machine_or_404(request, q["machine"])["id"]
    try:
        rows = store.list_actions(machine_id=mid, status=q.get("status") or None,
                                  before=q.get("before") or None, limit=int(q.get("limit") or 50))
    except ValueError:
        return err("bad paging values")
    return web.json_response({"actions": [_with_full_args(request, a) for a in rows]})


async def new_code(request):
    owner_only(request)
    data = await body(request) if request.can_read_body else {}
    hub = request.app[HUB]
    url = str(data.get("url") or hub.public_url or f"{request.scheme}://{request.host}").rstrip("/")
    minutes = max(1, min(int(data.get("minutes") or CODE_TTL_MINUTES), 24 * 60))
    token = request.app[STORE].create_join_token(minutes * 60)
    local = any(h in url for h in ("://127.", "://localhost", "://[::1]"))
    return web.json_response({"code": setupcode.make(url, token), "hub": url, "expires": time.time() + minutes * 60,
                              "local_only": local})


async def rotate_owner(request):
    owner_only(request)
    token = request.app[STORE].rotate_owner()
    write_private(request.app[DATA] / "owner-token", token)
    return web.json_response({"token": token})


async def list_apps(request):
    owner_only(request)
    return web.json_response({"apps": request.app[STORE].list_apps()})


async def new_app(request):
    owner_only(request)
    data = await body(request)
    name = str(data.get("name") or "").strip()
    if not name:
        return err("give the app a name, like claude-code")
    tid, token = request.app[STORE].create_token("app", name)
    return web.json_response({"id": tid, "name": name, "token": token})


async def remove_app(request):
    owner_only(request)
    if not request.app[STORE].revoke_token(request.match_info["tid"]):
        return err("no such app", 404)
    return web.json_response({"removed": True})
