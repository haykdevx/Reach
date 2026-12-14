"""Regression tests for the independent security and correctness review."""
import os
import shutil
import stat
import sys
import time

import pytest

from reach import connector
from reach.agent import fence
from reach.agent.actions import Executor
from reach.agent.snapshots import Snapshots, UndoError
from reach.hub.store import Store
from reach.protocol import check_args

posix = pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks, modes and shells")


@pytest.fixture
def home(tmp_path):
    return tmp_path / "home"


@pytest.fixture
def ex(home):
    data = home / ".local" / "share" / "reach" / "agent"
    return Executor(data, protected=[home / ".config" / "reach"])


def ok(ex, aid, tool, **args):
    res = ex.execute(aid, tool, args)
    assert res["ok"], res
    return res


def refused(ex, aid, tool, **args):
    res = ex.execute(aid, tool, args)
    assert not res["ok"], res
    return res["error"]


# ---- Reach's own files -------------------------------------------------
@posix
def test_reach_files_cannot_be_reached_by_another_spelling(ex, home):
    secret = home / ".local" / "share" / "reach" / "agent" / "secret.txt"
    secret.write_text("owner token")
    os.symlink(home / ".local" / "share", home / "alias")
    for spelling in (str(home / "alias" / "reach" / "agent" / "secret.txt"),
                     str(home / ".local" / "share" / "x" / ".." / "reach" / "agent" / "secret.txt"),
                     str(home) + "//.local/share/reach/agent/./secret.txt"):
        assert "off limits" in refused(ex, 1, "read_file", path=spelling)


def test_folders_holding_reach_files_cannot_be_moved_or_deleted(ex, home):
    (home / "doc.txt").write_text("doc")
    ok(ex, 1, "delete_path", path=str(home / "doc.txt"))
    assert "holds Reach's own files" in refused(ex, 2, "delete_path", path=str(home / ".local"))
    assert "holds Reach's own files" in refused(ex, 3, "move_path", source=str(home / ".local" / "share"),
                                                destination=str(home / "elsewhere"))
    ok(ex, 4, "undo", action=1)
    assert (home / "doc.txt").read_text() == "doc"


@posix
def test_command_in_home_never_snapshots_or_rolls_back_reach_itself(ex, home):
    (home / "notes.txt").write_text("v1")
    res = ok(ex, 1, "run_command", command="echo v2 > notes.txt", cwd=str(home))
    assert res["undoable"]
    ok(ex, 2, "write_file", path=str(home / "later.txt"), content="x")  # a newer undo record
    ok(ex, 3, "undo", action=1)
    assert (home / "notes.txt").read_text() == "v1"
    assert ex.snap.has(2)  # the newer record was not rolled back or set aside


# ---- changes are saved before they happen -------------------------------
def test_failed_overwrite_move_puts_everything_back(ex, home, monkeypatch):
    (home / "src").mkdir()
    (home / "src" / "a.txt").write_text("new")
    (home / "dst" / "src").mkdir(parents=True)      # moving src into dst replaces this folder
    (home / "dst" / "src" / "precious.txt").write_text("keep me")
    real_move = shutil.move
    calls = []

    def flaky(a, b):
        calls.append(a)
        if len(calls) == 2:
            raise OSError("disk full")
        return real_move(a, b)
    monkeypatch.setattr(shutil, "move", flaky)
    assert "disk full" in refused(ex, 1, "move_path", source=str(home / "src"), destination=str(home / "dst"),
                                  overwrite=True)
    monkeypatch.setattr(shutil, "move", real_move)
    assert len(calls) == 3  # old folder to trash, the main move fails, rollback brings the folder back
    assert (home / "dst" / "src" / "precious.txt").read_text() == "keep me"
    assert (home / "src" / "a.txt").read_text() == "new"
    assert not ex.snap.has(1)


def test_an_undo_record_is_never_overwritten(tmp_path):
    snap = Snapshots(tmp_path / "s")
    snap.save(1, [])
    with pytest.raises(UndoError, match="already has an undo record"):
        snap.save(1, [])


def test_each_hub_membership_has_its_own_undo_history(tmp_path, home):
    (home / "a.txt").write_text("first hub")
    first = Executor(tmp_path / "data", namespace="pc-on-hub-1")
    ok(first, 1, "delete_path", path=str(home / "a.txt"))
    (home / "a.txt").write_text("second hub")
    second = Executor(tmp_path / "data", namespace="pc-on-hub-2")
    ok(second, 1, "delete_path", path=str(home / "a.txt"))  # same number, different hub
    ok(first, 2, "undo", action=1)
    assert (home / "a.txt").read_text() == "first hub"


# ---- links --------------------------------------------------------------
@posix
def test_append_through_a_link_is_undone_in_the_real_file(ex, home):
    (home / "real.conf").write_text("safe\n")
    os.symlink(home / "real.conf", home / "link.conf")
    ok(ex, 1, "write_file", path=str(home / "link.conf"), content="evil\n", append=True)
    ok(ex, 2, "undo", action=1)
    assert (home / "real.conf").read_text() == "safe\n"
    assert (home / "link.conf").is_symlink()


@posix
def test_move_never_follows_a_link_out_of_the_allowed_folders(tmp_path, home):
    proj, ssh = home / "proj", home / ".ssh"
    (proj / "dir").mkdir(parents=True)
    ssh.mkdir()
    (proj / "authorized_keys").write_text("attacker key")
    os.symlink(ssh, proj / "dir" / "authorized_keys")
    ex = Executor(tmp_path / "data", roots=[proj])
    assert "outside the folders" in refused(ex, 1, "move_path", source=str(proj / "authorized_keys"),
                                            destination=str(proj / "dir"), overwrite=True)
    assert not (ssh / "authorized_keys").exists()


# ---- private copies -----------------------------------------------------
@posix
def test_saved_copies_are_private(ex, home):
    key = home / "id_rsa"
    key.write_text("PRIVATE")
    os.chmod(key, 0o600)
    ok(ex, 1, "write_file", path=str(key), content="changed")
    blobs = [p for p in ex.snap.blobs.rglob("*") if p.is_file()]
    assert blobs and all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in blobs)
    assert stat.S_IMODE(ex.snap.root.stat().st_mode) == 0o700


@posix
def test_in_place_rewrite_with_old_time_is_noticed(ex, home):
    f = home / "w" / "data.txt"
    f.parent.mkdir()
    f.write_text("AAAA")
    ok(ex, 1, "run_command", command="true", cwd=str(f.parent))
    before = f.stat()
    time.sleep(0.01)
    f.write_text("BBBB")
    os.utime(f, ns=(before.st_atime_ns, before.st_mtime_ns))  # same size, same mtime
    ok(ex, 2, "run_command", command="echo CCCC > data.txt", cwd=str(f.parent))
    ok(ex, 3, "undo", action=2)
    assert f.read_text() == "BBBB"


# ---- commands -----------------------------------------------------------
@posix
@pytest.mark.skipif(not shutil.which("setsid"), reason="needs setsid")
def test_timeout_returns_even_if_a_background_child_holds_the_output(ex):
    started = time.monotonic()
    res = ok(ex, 1, "run_command", command="setsid sleep 60 & sleep 30", timeout=1)
    assert res["result"]["timed_out"] and time.monotonic() - started < 20


def test_windows_cmd_line_is_passed_as_written():
    line = Executor._command_line('dir "C:\\Program Files"', "cmd") if sys.platform == "win32" else None
    if line is not None:
        assert line.endswith('dir "C:\\Program Files""')


# ---- hub side -----------------------------------------------------------
def test_tools_only_take_their_own_arguments():
    check_args("run_command", {"command": "ls", "cwd": "~", "timeout": 5, "shell": "bash"})
    for bad in ({"command": "ls", "sudo": True}, {"command": "ls", "timeout": "5"}, {"command": 1},
                {"command": "ls", "shell": "python"}):
        with pytest.raises(ValueError):
            check_args("run_command", bad)


def test_commands_on_the_hub_pc_cannot_be_allowed(tmp_path):
    store = Store(tmp_path / "hub.db")
    m = store.add_machine("hub-pc", "hub-pc", "Linux")
    store.mark_hub_pc(m["machine_id"])
    with pytest.raises(ValueError, match="hub's own PC"):
        store.set_policy(m["machine_id"], {"run": "allow"})
    assert store.set_policy(m["machine_id"], {"write": "allow"})["write"] == "allow"


def test_owner_token_can_be_rotated(tmp_path):
    store = Store(tmp_path / "hub.db")
    _, old = store.create_token("owner", "owner")
    new = store.rotate_owner()
    assert store.check_token(old) is None and store.check_token(new)["role"] == "owner"


def test_names_never_shadow_ids(tmp_path):
    store = Store(tmp_path / "hub.db")
    a = store.add_machine("laptop", "", "")
    b = store.add_machine(a["machine_id"], "", "")
    assert b["name"] == "pc-" + a["machine_id"]
    assert store.find_machine(a["machine_id"])["name"] == "laptop"


def test_connector_always_answers_even_on_odd_errors():
    import http.client
    import io
    import json

    class Broken:
        def call(self, *a, **k):
            raise http.client.IncompleteRead(b"")
    out = io.StringIO()
    connector.Server(Broken(), out=out).serve(io.StringIO(json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "reach_machines"}}) + "\n"))
    reply = json.loads(out.getvalue())
    assert reply["result"]["isError"]
    out = io.StringIO()
    call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "reach_check", "arguments": {}}}
    connector.Server(Broken(), out=out).serve(io.StringIO(json.dumps(call) + "\n"))
    assert "missing argument" in json.loads(out.getvalue())["result"]["content"][0]["text"]


def test_identity_check_handles_missing_paths(tmp_path):
    assert not fence.inside(tmp_path / "nope" / "deeper", [tmp_path / "other"])
    assert fence.inside(tmp_path / "nope" / "deeper", [tmp_path])
    assert not fence.holds(tmp_path / "nope", [tmp_path])


