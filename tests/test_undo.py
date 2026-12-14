"""The undo engine: every change the AI makes can be put back, and nothing is ever destroyed."""
import json
import os
import sys
import time
from pathlib import Path

import pytest

from reach.agent import snapshots
from reach.agent.actions import Executor

posix_shell = pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands and symlinks")


@pytest.fixture
def ex(tmp_path):
    return Executor(tmp_path / "agent")


@pytest.fixture
def work(tmp_path):
    w = tmp_path / "work"
    w.mkdir()
    return w


def run(ex, aid, tool, **args):
    res = ex.execute(aid, tool, args)
    assert res["ok"], res
    return res


def files_in(folder: Path) -> dict:
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}


def aside_contents(ex) -> list:
    return sorted(p.name for p in ex.snap.undo_trash.rglob("*") if p.is_file())


def test_write_new_file_in_new_folder_then_undo(ex, work):
    target = work / "a" / "b" / "note.txt"
    res = run(ex, 1, "write_file", path=str(target), content="hello")
    assert res["undoable"] and target.read_text() == "hello"
    run(ex, 2, "undo", action=1)
    assert not (work / "a").exists()
    assert aside_contents(ex) == ["note.txt"]  # set aside, not destroyed


@posix_shell
def test_overwrite_then_undo_restores_old_content_and_mode(ex, work):
    f = work / "script.sh"
    f.write_text("old")
    os.chmod(f, 0o750)
    run(ex, 1, "write_file", path=str(f), content="new")
    assert f.read_text() == "new"
    run(ex, 2, "undo", action=1)
    assert f.read_text() == "old"
    assert os.stat(f).st_mode & 0o777 == 0o750


def test_append_then_undo(ex, work):
    f = work / "log.txt"
    f.write_text("one\n")
    run(ex, 1, "write_file", path=str(f), content="two\n", append=True)
    assert f.read_text() == "one\ntwo\n"
    run(ex, 2, "undo", action=1)
    assert f.read_text() == "one\n"


def test_delete_goes_to_trash_and_undo_brings_it_back(ex, work):
    d = work / "photos"
    (d / "2024").mkdir(parents=True)
    (d / "2024" / "a.jpg").write_bytes(b"\xff\xd8 jpeg")
    run(ex, 1, "delete_path", path=str(d))
    assert not d.exists()
    run(ex, 2, "undo", action=1)
    assert (d / "2024" / "a.jpg").read_bytes() == b"\xff\xd8 jpeg"


def test_move_and_overwrite_then_undo(ex, work):
    (work / "src.txt").write_text("source")
    (work / "dst.txt").write_text("was here")
    res = ex.execute(1, "move_path", {"source": str(work / "src.txt"), "destination": str(work / "dst.txt")})
    assert not res["ok"] and "already exists" in res["error"]
    run(ex, 2, "move_path", source=str(work / "src.txt"), destination=str(work / "dst.txt"), overwrite=True)
    assert (work / "dst.txt").read_text() == "source" and not (work / "src.txt").exists()
    run(ex, 3, "undo", action=2)
    assert (work / "src.txt").read_text() == "source"
    assert (work / "dst.txt").read_text() == "was here"


def test_move_into_new_folder_then_undo(ex, work):
    (work / "f.txt").write_text("x")
    run(ex, 1, "move_path", source=str(work / "f.txt"), destination=str(work / "new" / "deep" / "f.txt"))
    run(ex, 2, "undo", action=1)
    assert (work / "f.txt").read_text() == "x"
    assert not (work / "new").exists()


def test_make_dir_then_undo(ex, work):
    run(ex, 1, "make_dir", path=str(work / "x" / "y"))
    assert (work / "x" / "y").is_dir()
    run(ex, 2, "undo", action=1)
    assert not (work / "x").exists()


@posix_shell
def test_command_in_folder_is_fully_undoable(ex, work):
    (work / "keep.txt").write_text("keep")
    (work / "edit.txt").write_text("before")
    (work / "gone.txt").write_text("precious")
    (work / "sub").mkdir()
    (work / "sub" / "deep.txt").write_text("deep")
    os.symlink("keep.txt", work / "link")
    before = files_in(work)
    cmd = ("echo after > edit.txt && rm gone.txt && rm -r sub && mkdir -p made/inner && "
           "echo new > made/inner/n.txt && echo extra > extra.txt")
    res = run(ex, 1, "run_command", command=cmd, cwd=str(work))
    assert res["result"]["exit_code"] == 0 and res["undoable"]
    assert not (work / "gone.txt").exists()
    run(ex, 2, "undo", action=1)
    assert files_in(work) == before
    assert not (work / "made").exists()
    assert os.readlink(work / "link") == "keep.txt"
    assert {"n.txt", "extra.txt", "edit.txt"} <= set(aside_contents(ex))


def test_command_without_folder_says_it_cannot_be_undone(ex):
    res = run(ex, 1, "run_command", command="echo hi")
    assert res["result"]["stdout"].strip() == "hi"
    assert not res["undoable"] and "cannot be undone" in res["undo_note"]


@posix_shell
def test_dependency_folders_are_skipped_and_left_alone(ex, work):
    (work / "app.js").write_text("v1")
    (work / "node_modules" / "left").mkdir(parents=True)
    (work / "node_modules" / "left" / "index.js").write_text("dep")
    res = run(ex, 1, "run_command", command="echo v2 > app.js && mkdir -p node_modules/new && touch node_modules/new/x",
              cwd=str(work))
    assert res["undoable"] and "node_modules folders are left as they are" in res["undo_note"]
    run(ex, 2, "undo", action=1)
    assert (work / "app.js").read_text() == "v1"
    assert (work / "node_modules" / "new" / "x").exists()  # not ours to touch
    assert (work / "node_modules" / "left" / "index.js").read_text() == "dep"


@posix_shell
def test_second_snapshot_reuses_saved_files(ex, work, monkeypatch):
    for i in range(20):
        (work / f"{i}.txt").write_text(str(i) * 1000)
    run(ex, 1, "run_command", command="true", cwd=str(work))
    reads = []
    real_put = ex.snap.put
    monkeypatch.setattr(ex.snap, "put", lambda p: reads.append(p) or real_put(p))
    (work / "3.txt").write_text("changed")
    run(ex, 2, "run_command", command="true", cwd=str(work))
    assert [p.name for p in reads] == ["3.txt"]


@posix_shell
def test_big_folder_is_not_snapshotted(ex, work, monkeypatch):
    monkeypatch.setattr(snapshots, "TREE_MAX_FILES", 3)
    for i in range(5):
        (work / f"{i}.txt").write_text(str(i))
    res = run(ex, 1, "run_command", command="true", cwd=str(work))
    assert not res["undoable"] and "more than 3 files" in res["undo_note"]


@posix_shell
def test_command_timeout_kills_it(ex):
    res = run(ex, 1, "run_command", command="sleep 30", timeout=1)
    assert res["result"]["timed_out"] and res["result"]["seconds"] < 10


def test_undo_twice_is_refused(ex, work):
    run(ex, 1, "write_file", path=str(work / "a.txt"), content="a")
    run(ex, 2, "undo", action=1)
    res = ex.execute(3, "undo", {"action": 1})
    assert not res["ok"] and "already undone" in res["error"]


def test_undo_after_later_edit_keeps_the_later_edit_aside(ex, work):
    f = work / "doc.txt"
    f.write_text("v1")
    run(ex, 1, "write_file", path=str(f), content="v2")
    f.write_text("v3 by the user")
    run(ex, 2, "undo", action=1)
    assert f.read_text() == "v1"
    kept = [p for p in ex.snap.undo_trash.rglob("doc.txt")]
    assert kept and kept[0].read_text() == "v3 by the user"


def test_reach_files_are_off_limits(tmp_path):
    ex = Executor(tmp_path / "agent", protected=[tmp_path / "cfg"])
    (tmp_path / "cfg").mkdir()
    (tmp_path / "cfg" / "agent.json").write_text("{}")
    res = ex.execute(1, "read_file", {"path": str(tmp_path / "cfg" / "agent.json")})
    assert not res["ok"] and "off limits" in res["error"]
    res = ex.execute(2, "delete_path", {"path": str(tmp_path / "agent" / "undo")})
    assert not res["ok"] and "off limits" in res["error"]


def test_pc_limits_win_over_the_hub(tmp_path, work):
    ex = Executor(tmp_path / "agent", caps=("read",), roots=[work])
    assert not ex.execute(1, "write_file", {"path": str(work / "x"), "content": ""})["ok"]
    assert not ex.execute(2, "run_command", {"command": "true"})["ok"]
    res = ex.execute(3, "list_dir", {"path": str(tmp_path)})
    assert not res["ok"] and "outside the folders" in res["error"]
    assert ex.execute(4, "list_dir", {"path": str(work)})["ok"]


def test_read_and_list(ex, work):
    (work / "t.txt").write_text("line\n" * 3)
    (work / "bin").write_bytes(b"\0\1\2")
    assert run(ex, 1, "read_file", path=str(work / "t.txt"))["result"]["content"] == "line\n" * 3
    assert run(ex, 2, "read_file", path=str(work / "bin"))["result"]["binary"]
    names = [e["name"] for e in run(ex, 3, "list_dir", path=str(work))["result"]["entries"]]
    assert names == ["bin", "t.txt"]
    assert run(ex, 4, "system_info")["result"]["cpus"]


def test_prune_forgets_old_history(ex, work):
    run(ex, 1, "write_file", path=str(work / "a.txt"), content="a")
    rec = ex.snap.records / "1.json"
    data = json.loads(rec.read_text())
    data["created"] = time.time() - 40 * 86400
    rec.write_text(json.dumps(data))
    assert ex.snap.prune() == 1
    assert not rec.exists()
