"""The hub's memory: machines, tokens, setup codes and the record of every action."""
import hashlib
import json
import re
import secrets
import sqlite3
import threading
import time
import uuid
from pathlib import Path

from ..protocol import DEFAULT_POLICY, valid_policy

SCHEMA = """
CREATE TABLE IF NOT EXISTS tokens(
  id TEXT PRIMARY KEY, hash TEXT UNIQUE NOT NULL, role TEXT NOT NULL, name TEXT NOT NULL,
  created REAL NOT NULL, revoked INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS join_codes(
  hash TEXT PRIMARY KEY, created REAL NOT NULL, expires REAL NOT NULL, used INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS machines(
  id TEXT PRIMARY KEY, name TEXT UNIQUE NOT NULL COLLATE NOCASE, hostname TEXT, os TEXT,
  secret_hash TEXT UNIQUE NOT NULL, policy TEXT NOT NULL, created REAL NOT NULL, last_seen REAL,
  hub_pc INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS actions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, machine_id TEXT NOT NULL, machine_name TEXT,
  actor TEXT NOT NULL, actor_role TEXT NOT NULL, tool TEXT NOT NULL, args TEXT NOT NULL, reason TEXT,
  risk TEXT NOT NULL, decision TEXT NOT NULL, status TEXT NOT NULL, decided_by TEXT, decided_at REAL,
  result TEXT, error TEXT, undoable INTEGER NOT NULL DEFAULT 0, undo_note TEXT,
  undo_of INTEGER, undone_by INTEGER, finished REAL);
CREATE INDEX IF NOT EXISTS actions_machine ON actions(machine_id, id);
CREATE INDEX IF NOT EXISTS actions_status ON actions(status);
"""

ACTION_FIELDS = {"status", "decided_by", "decided_at", "result", "error", "undoable", "undo_note",
                 "undone_by", "finished"}


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_secret(prefix: str) -> str:
    return f"{prefix}_{secrets.token_urlsafe(32)}"


class Store:
    def __init__(self, path: Path):
        self.db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.executescript(SCHEMA)
            cols = {r[1] for r in self.db.execute("PRAGMA table_info(machines)")}
            if "hub_pc" not in cols:
                self.db.execute("ALTER TABLE machines ADD COLUMN hub_pc INTEGER NOT NULL DEFAULT 0")
            # Nothing can still be in flight after a restart.
            now = time.time()
            self.db.execute("UPDATE actions SET status='expired', finished=? WHERE status='pending'", (now,))
            self.db.execute("UPDATE actions SET status='failed', error=?, finished=? "
                            "WHERE status IN ('approved','running')", ("the hub restarted before it finished", now))

    def _q(self, sql: str, args=()):
        with self.lock:
            return self.db.execute(sql, args)

    # ---- tokens ----------------------------------------------------------
    def has_owner(self) -> bool:
        return self._q("SELECT 1 FROM tokens WHERE role='owner' AND revoked=0").fetchone() is not None

    def create_token(self, role: str, name: str) -> tuple[str, str]:
        token = new_secret("rch_owner" if role == "owner" else "rch_app")
        tid = uuid.uuid4().hex[:12]
        self._q("INSERT INTO tokens(id,hash,role,name,created) VALUES(?,?,?,?,?)",
                (tid, hash_token(token), role, name.strip()[:60] or role, time.time()))
        return tid, token

    def check_token(self, token: str):
        row = self._q("SELECT id, role, name FROM tokens WHERE hash=? AND revoked=0",
                      (hash_token(token),)).fetchone()
        return dict(row) if row else None

    def list_apps(self) -> list[dict]:
        rows = self._q("SELECT id, name, created FROM tokens WHERE role='app' AND revoked=0 ORDER BY created")
        return [dict(r) for r in rows]

    def revoke_token(self, tid: str) -> bool:
        return self._q("UPDATE tokens SET revoked=1 WHERE id=? AND role='app'", (tid,)).rowcount == 1

    def rotate_owner(self) -> str:
        """Retire every owner token and make a new one."""
        self._q("UPDATE tokens SET revoked=1 WHERE role='owner'")
        return self.create_token("owner", "owner")[1]

    # ---- setup codes -----------------------------------------------------
    def create_join_token(self, ttl: float) -> str:
        token = secrets.token_urlsafe(24)
        now = time.time()
        self._q("INSERT INTO join_codes(hash,created,expires) VALUES(?,?,?)", (hash_token(token), now, now + ttl))
        return token

    def use_join_token(self, token: str) -> bool:
        cur = self._q("UPDATE join_codes SET used=1 WHERE hash=? AND used=0 AND expires>?",
                      (hash_token(token), time.time()))
        return cur.rowcount == 1

    # ---- machines --------------------------------------------------------
    def add_machine(self, name: str, hostname: str, os_name: str) -> dict:
        base = "".join(c for c in (name or hostname or "pc").strip() if c.isalnum() or c in "-_ .")[:40] or "pc"
        if re.fullmatch(r"[0-9a-f]{12}", base):
            base = "pc-" + base  # never look like another PC's id
        secret = new_secret("rch_pc")
        mid = uuid.uuid4().hex[:12]
        for n in range(1, 100):
            final = base if n == 1 else f"{base}-{n}"
            try:
                self._q("INSERT INTO machines(id,name,hostname,os,secret_hash,policy,created) VALUES(?,?,?,?,?,?,?)",
                        (mid, final, hostname[:100], os_name[:100], hash_token(secret),
                         json.dumps(DEFAULT_POLICY), time.time()))
                return {"machine_id": mid, "name": final, "secret": secret}
            except sqlite3.IntegrityError:
                continue
        raise RuntimeError("too many PCs with that name")

    @staticmethod
    def _machine(row) -> dict:
        d = dict(row)
        d.pop("secret_hash", None)
        d["policy"] = json.loads(d["policy"])
        d["hub_pc"] = bool(d.get("hub_pc"))
        return d

    def machine_by_secret(self, secret: str):
        row = self._q("SELECT * FROM machines WHERE secret_hash=?", (hash_token(secret),)).fetchone()
        return self._machine(row) if row else None

    def find_machine(self, key: str):
        row = (self._q("SELECT * FROM machines WHERE id=?", (key,)).fetchone()
               or self._q("SELECT * FROM machines WHERE name=? COLLATE NOCASE", (key,)).fetchone())
        return self._machine(row) if row else None

    def list_machines(self) -> list[dict]:
        return [self._machine(r) for r in self._q("SELECT * FROM machines ORDER BY name")]

    def mark_hub_pc(self, mid: str) -> None:
        self._q("UPDATE machines SET hub_pc=1 WHERE id=?", (mid,))
        m = self.find_machine(mid)
        if m and m["policy"].get("run") == "allow":
            self.set_policy(mid, {**m["policy"], "run": "ask"})

    def set_policy(self, mid: str, policy: dict) -> dict:
        clean = valid_policy(policy)
        m = self.find_machine(mid)
        if m and m["hub_pc"] and clean["run"] == "allow":
            raise ValueError("commands on the hub's own PC cannot be set to Allow: a command there could read "
                             "the owner key. Use Ask me.")
        self._q("UPDATE machines SET policy=? WHERE id=?", (json.dumps(clean), mid))
        return clean

    def touch(self, mid: str) -> None:
        self._q("UPDATE machines SET last_seen=? WHERE id=?", (time.time(), mid))

    def remove_machine(self, mid: str) -> bool:
        return self._q("DELETE FROM machines WHERE id=?", (mid,)).rowcount == 1

    # ---- the record ------------------------------------------------------
    def create_action(self, machine: dict, actor: dict, tool: str, args: dict, reason: str,
                      risk: str, decision: str, status: str, undo_of=None) -> int:
        cur = self._q(
            "INSERT INTO actions(ts,machine_id,machine_name,actor,actor_role,tool,args,reason,risk,decision,"
            "status,undo_of) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (time.time(), machine["id"], machine["name"], actor["name"], actor["role"], tool,
             json.dumps(args), (reason or "")[:500], risk, decision, status, undo_of))
        return cur.lastrowid

    def update_action(self, aid: int, **fields) -> None:
        bad = set(fields) - ACTION_FIELDS
        if bad:
            raise ValueError(f"cannot change {bad}")
        if "result" in fields and fields["result"] is not None:
            fields["result"] = json.dumps(fields["result"])
        cols = ", ".join(f"{k}=?" for k in fields)
        self._q(f"UPDATE actions SET {cols} WHERE id=?", (*fields.values(), aid))  # noqa: S608 - names come from ACTION_FIELDS

    @staticmethod
    def _action(row) -> dict:
        d = dict(row)
        d["args"] = json.loads(d["args"])
        d["result"] = json.loads(d["result"]) if d["result"] else None
        d["undoable"] = bool(d["undoable"])
        return d

    def get_action(self, aid: int):
        row = self._q("SELECT * FROM actions WHERE id=?", (aid,)).fetchone()
        return self._action(row) if row else None

    def list_actions(self, machine_id=None, status=None, before=None, limit=50) -> list[dict]:
        sql, args = "SELECT * FROM actions WHERE 1=1", []
        if machine_id:
            sql += " AND machine_id=?"
            args.append(machine_id)
        if status:
            sql += " AND status=?"
            args.append(status)
        if before:
            sql += " AND id<?"
            args.append(int(before))
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(max(1, min(int(limit), 500)))
        return [self._action(r) for r in self._q(sql, args)]

    def undo_in_flight(self, aid: int) -> bool:
        row = self._q("SELECT 1 FROM actions WHERE undo_of=? AND status IN ('pending','approved','running')",
                      (aid,)).fetchone()
        return row is not None
