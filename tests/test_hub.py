"""Hub + a real agent over a real WebSocket: approvals, policy, the record and undo."""
import asyncio
from pathlib import Path

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from reach.agent.client import Agent, join
from reach.hub.server import make_app
from reach.setupcode import parse


class World:
    def __init__(self, server: TestServer, data: Path):
        self.server = server
        self.url = str(server.make_url("")).rstrip("/")
        self.owner = (data / "owner-token").read_text().strip()
        self.http = aiohttp.ClientSession()

    async def call(self, method, path, token, payload=None):
        async with self.http.request(method, self.url + path, json=payload,
                                     headers={"Authorization": f"Bearer {token}"} if token else {}) as r:
            return r.status, await r.json(content_type=None)

    async def ok(self, method, path, token, payload=None):
        status, data = await self.call(method, path, token, payload)
        assert status == 200, (status, data)
        return data


def scenario(test):
    """Start a hub, join one PC with a setup code, run its agent, then run the test."""
    def wrapper(tmp_path):
        async def main():
            data = tmp_path / "hub"
            server = TestServer(make_app(data))
            await server.start_server()
            w = World(server, data)
            code = (await w.ok("POST", "/api/codes", w.owner, {}))["code"]
            cfg = await join(code, name="studio", path=tmp_path / "agent.json")
            agent = Agent(cfg, tmp_path / "agent-data")
            task = asyncio.create_task(agent.run_forever())
            await asyncio.wait_for(agent.connected.wait(), 10)
            w.app = (await w.ok("POST", "/api/apps", w.owner, {"name": "claude-code"}))["token"]
            w.work = tmp_path / "home" / "work"
            w.work.mkdir(parents=True)
            try:
                await test(w)
            finally:
                task.cancel()
                await w.http.close()
                await server.close()
        asyncio.run(main())
    wrapper.__name__ = test.__name__
    return wrapper


@scenario
async def test_reading_is_allowed_straight_away(w):
    (w.work / "notes.txt").write_text("hi")
    a = await w.ok("POST", "/api/actions", w.app,
                   {"machine": "studio", "tool": "read_file", "args": {"path": str(w.work / "notes.txt")}})
    assert a["status"] == "done" and a["result"]["content"] == "hi"
    assert a["actor"] == "claude-code" and a["decided_by"] == "policy"


@scenario
async def test_changes_wait_for_the_owner_and_the_ai_cannot_approve(w):
    target = w.work / "plan.md"
    a = await w.ok("POST", "/api/actions?wait=0", w.app,
                   {"machine": "studio", "tool": "write_file", "reason": "draft the plan",
                    "args": {"path": str(target), "content": "# Plan"}})
    assert a["status"] == "pending" and not target.exists()
    status, _ = await w.call("POST", f"/api/actions/{a['id']}/approve", w.app)
    assert status == 403
    pending = await w.ok("GET", "/api/record?status=pending", w.owner)
    assert [p["id"] for p in pending["actions"]] == [a["id"]]
    assert pending["actions"][0]["reason"] == "draft the plan"
    await w.ok("POST", f"/api/actions/{a['id']}/approve", w.owner)
    done = await w.ok("GET", f"/api/actions/{a['id']}?wait=10", w.app)
    assert done["status"] == "done" and done["undoable"] and target.read_text() == "# Plan"
    assert done["decided_by"] == "owner"


@scenario
async def test_owner_says_no(w):
    a = await w.ok("POST", "/api/actions?wait=0", w.app,
                   {"machine": "studio", "tool": "run_command", "args": {"command": "touch nope"}})
    await w.ok("POST", f"/api/actions/{a['id']}/deny", w.owner)
    a = await w.ok("GET", f"/api/actions/{a['id']}", w.app)
    assert a["status"] == "denied"


@scenario
async def test_policy_deny_and_allow(w):
    await w.ok("PUT", "/api/machines/studio/policy", w.owner, {"run": "deny"})
    a = await w.ok("POST", "/api/actions", w.app, {"machine": "studio", "tool": "run_command",
                                                   "args": {"command": "echo hi"}})
    assert a["status"] == "denied" and a["decided_by"] == "policy"
    await w.ok("PUT", "/api/machines/studio/policy", w.owner, {"run": "allow"})
    a = await w.ok("POST", "/api/actions", w.app, {"machine": "studio", "tool": "run_command",
                                                   "args": {"command": "echo hi"}})
    assert a["status"] == "done" and a["result"]["stdout"].strip() == "hi"
    status, _ = await w.call("PUT", "/api/machines/studio/policy", w.app, {"run": "allow"})
    assert status == 403
    status, data = await w.call("PUT", "/api/machines/studio/policy", w.owner, {"run": "yolo"})
    assert status == 400


@scenario
async def test_undo_round_trip(w):
    f = w.work / "config.yml"
    f.write_text("port: 80\n")
    await w.ok("PUT", "/api/machines/studio/policy", w.owner, {"write": "allow"})
    a = await w.ok("POST", "/api/actions", w.app, {"machine": "studio", "tool": "write_file",
                                                   "args": {"path": str(f), "content": "port: 8080\n"}})
    assert f.read_text() == "port: 8080\n"
    u = await w.ok("POST", f"/api/actions/{a['id']}/undo", w.app, {"reason": "wrong port"})
    assert u["status"] == "done" and u["undo_of"] == a["id"]
    assert f.read_text() == "port: 80\n"
    original = await w.ok("GET", f"/api/actions/{a['id']}", w.app)
    assert original["undone_by"] == u["id"] and not original["undoable"]
    status, data = await w.call("POST", f"/api/actions/{a['id']}/undo", w.app, {})
    assert status == 409


@scenario
async def test_record_keeps_everything_and_big_args_are_trimmed(w):
    await w.ok("PUT", "/api/machines/studio/policy", w.owner, {"write": "allow"})
    await w.ok("POST", "/api/actions", w.app, {"machine": "studio", "tool": "write_file",
                                               "args": {"path": str(w.work / "big.txt"), "content": "x" * 50000}})
    assert (w.work / "big.txt").stat().st_size == 50000  # the PC got everything
    rec = (await w.ok("GET", "/api/record", w.owner))["actions"]
    assert len(rec[0]["args"]["content"]) < 2100  # the record keeps a preview


@scenario
async def test_strangers_and_bad_codes_are_kept_out(w):
    status, _ = await w.call("GET", "/api/machines", None)
    assert status == 401
    status, _ = await w.call("GET", "/api/machines", "rch_app_made_up")
    assert status == 401
    status, _ = await w.call("POST", "/api/join", None, {"token": "guess", "name": "evil"})
    assert status == 403
    code = (await w.ok("POST", "/api/codes", w.owner, {}))["code"]
    from reach.setupcode import parse
    _, token = parse(code)
    await w.ok("POST", "/api/join", None, {"token": token, "name": "laptop"})
    status, _ = await w.call("POST", "/api/join", None, {"token": token, "name": "again"})
    assert status == 403  # a setup code works once
    status, _ = await w.call("POST", "/api/codes", w.app, {})
    assert status == 403  # AI apps cannot add PCs


@scenario
async def test_offline_pc_and_removed_app(w):
    code = (await w.ok("POST", "/api/codes", w.owner, {}))["code"]
    from reach.setupcode import parse
    _, token = parse(code)
    await w.ok("POST", "/api/join", None, {"token": token, "name": "laptop"})
    a = await w.ok("POST", "/api/actions", w.app, {"machine": "laptop", "tool": "list_dir", "args": {"path": "~"}})
    assert a["status"] == "failed" and "offline" in a["error"]
    apps = (await w.ok("GET", "/api/apps", w.owner))["apps"]
    await w.ok("DELETE", f"/api/apps/{apps[0]['id']}", w.owner)
    status, _ = await w.call("GET", "/api/machines", w.app)
    assert status == 401


@scenario
async def test_machines_view(w):
    ms = (await w.ok("GET", "/api/machines", w.app))["machines"]
    assert [m["name"] for m in ms] == ["studio"]
    assert ms[0]["online"] and ms[0]["caps"] == ["read", "write", "run"]
    assert ms[0]["policy"] == {"read": "allow", "write": "ask", "run": "ask"}
    assert "secret_hash" not in ms[0]


def test_phone_notification_when_something_waits(tmp_path):
    async def main():
        got = []

        async def capture(request):
            got.append((dict(request.headers), await request.text()))
            return web.Response(text="ok")
        sink = web.Application()
        sink.router.add_post("/topic", capture)
        sink_server = TestServer(sink)
        await sink_server.start_server()
        data = tmp_path / "hub"
        sink_url = str(sink_server.make_url("/topic"))
        server = TestServer(make_app(data, public_url="https://hub.example", notify_url=sink_url))
        await server.start_server()
        w = World(server, data)
        _, token = parse((await w.ok("POST", "/api/codes", w.owner, {}))["code"])
        await w.ok("POST", "/api/join", None, {"token": token, "name": "laptop"})
        app = (await w.ok("POST", "/api/apps", w.owner, {"name": "claude-code"}))["token"]
        await w.ok("POST", "/api/actions?wait=0", app, {"machine": "laptop", "tool": "run_command",
                                                         "args": {"command": "cat ~/.ssh/id_rsa"}})
        for _ in range(50):
            if got:
                break
            await asyncio.sleep(0.05)
        headers, body = got[0]
        assert body == "claude-code wants to run a command on laptop (#1)."
        assert "id_rsa" not in body  # details stay home unless the owner asks for them
        assert headers["Title"] == "Reach: approval needed" and headers["Click"] == "https://hub.example/"
        await w.http.close()
        await server.close()
        await sink_server.close()
    asyncio.run(main())
