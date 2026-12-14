"""The agent: joins a hub once, then keeps a connection open and does the jobs it is sent."""
import asyncio
import json
import logging
import platform
import socket
from pathlib import Path

import aiohttp

from .. import __version__, setupcode
from ..paths import config_dir, data_dir, write_private
from .actions import Executor

log = logging.getLogger("reach.agent")
ALL_CAPS = ("read", "write", "run")


class Revoked(Exception):
    """The hub no longer knows this PC."""


def config_file() -> Path:
    return config_dir() / "agent.json"


def load_config(path: Path | None = None) -> dict | None:
    path = path or config_file()
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def save_config(cfg: dict, path: Path | None = None) -> None:
    write_private(path or config_file(), json.dumps(cfg, indent=2))


async def join(code: str, name: str | None = None, caps=ALL_CAPS, roots=None,
               path: Path | None = None) -> dict:
    url, token = setupcode.parse(code)
    body = {"token": token, "name": name or socket.gethostname(), "hostname": socket.gethostname(),
            "os": f"{platform.system()} {platform.release()}"}
    async with aiohttp.ClientSession() as session:
        async with session.post(url + "/api/join", json=body,
                                timeout=aiohttp.ClientTimeout(total=30)) as resp:
            data = await resp.json(content_type=None)
            if resp.status != 200:
                raise RuntimeError(data.get("error") or f"the hub answered {resp.status}")
    cfg = {"hub": url, "machine_id": data["machine_id"], "name": data["name"],
           "secret": data["secret"], "caps": list(caps), "roots": list(roots or [])}
    save_config(cfg, path)
    return cfg


class Agent:
    def __init__(self, cfg: dict, data: Path | None = None):
        self.cfg = cfg
        self.caps = tuple(c for c in cfg.get("caps") or ALL_CAPS if c in ALL_CAPS)
        # Undo history is kept per hub membership, so a fresh hub's action #1 never meets an old #1.
        self.executor = Executor(Path(data or data_dir() / "agent"), caps=self.caps, roots=cfg.get("roots"),
                                 protected=[config_dir(), data_dir()], namespace=cfg.get("machine_id", ""))
        self.connected = asyncio.Event()
        self._send_lock = asyncio.Lock()
        self._unsent: dict[int, dict] = {}   # results the hub has not received yet

    async def run_forever(self) -> None:
        await asyncio.to_thread(self.executor.snap.prune)
        delay = 1
        while True:
            try:
                await self._session()
                delay = 1
            except Revoked:
                log.error("The hub has removed this PC. Join again with a new setup code.")
                return
            except (aiohttp.ClientError, OSError, asyncio.TimeoutError) as exc:
                log.warning("Hub unreachable (%s); trying again in %ss", exc or type(exc).__name__, delay)
            self.connected.clear()
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)

    async def _session(self) -> None:
        hub = self.cfg["hub"]
        ws_url = hub.replace("http", "ws", 1) + "/ws/agent"
        headers = {"Authorization": f"Bearer {self.cfg['secret']}"}
        async with aiohttp.ClientSession() as session:
            try:
                ws = await session.ws_connect(ws_url, headers=headers, heartbeat=25)
            except aiohttp.WSServerHandshakeError as exc:
                if exc.status in (401, 403):
                    raise Revoked() from exc
                raise
            async with ws:
                await ws.send_json({"type": "hello", "version": __version__, "caps": list(self.caps),
                                    "roots": self.cfg.get("roots") or [], "hostname": socket.gethostname(),
                                    "os": f"{platform.system()} {platform.release()}"})
                log.info("Connected to %s as %s", hub, self.cfg.get("name"))
                for aid, res in list(self._unsent.items()):  # finished while the hub was away
                    async with self._send_lock:
                        await ws.send_json(res)
                    self._unsent.pop(aid, None)
                self.connected.set()
                jobs = set()
                async for msg in ws:
                    if msg.type != aiohttp.WSMsgType.TEXT:
                        if msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                            break
                        continue
                    data = json.loads(msg.data)
                    if data.get("type") == "job":
                        task = asyncio.create_task(self._job(ws, data))
                        jobs.add(task)
                        task.add_done_callback(jobs.discard)

    async def _job(self, ws, job: dict) -> None:
        log.info("Action #%s: %s", job.get("id"), job.get("tool"))
        res = await asyncio.to_thread(self.executor.execute, job["id"], job["tool"], job.get("args") or {})
        res.update(type="result", id=job["id"])
        self._unsent[job["id"]] = res
        try:
            async with self._send_lock:
                await ws.send_json(res)
            self._unsent.pop(job["id"], None)
        except (ConnectionError, RuntimeError, aiohttp.ClientError) as exc:
            log.warning("Could not send the result of #%s yet (%s); it goes when the hub is back", job["id"], exc)
