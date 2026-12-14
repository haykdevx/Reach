"""Undo for everything an AI does on this PC.

Before a change the agent writes down how things were: file contents go into a
content-addressed blob store and deleted things go into Reach's own trash.
Undo puts them back. Undo never destroys anything either: whatever it has to
move out of the way (a file the AI created, a newer edit) goes to undo-trash.
"""
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import threading
import time
import uuid
from pathlib import Path

TREE_MAX_FILES = 20000              # files looked at in one folder snapshot
TREE_MAX_NEW_BYTES = 500 * 1024 * 1024  # bytes not already saved from an earlier snapshot
RETENTION_DAYS = 30
# Folders a command may rebuild from scratch. They are left as they are, never saved or touched by undo.
SKIP_DIRS = frozenset({
    "node_modules", ".venv", "venv", "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox",
    ".gradle", ".next", ".nuxt", ".svelte-kit", ".parcel-cache", ".turbo", ".cache", ".terraform", ".idea",
})


class UndoError(Exception):
    pass


def _sha_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _exists(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _private_dir(path: Path) -> None:
    """A folder only this user can open: saved copies of private files must stay private."""
    path.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(path, 0o700)


class Snapshots:
    def __init__(self, root: Path, skip=None):
        self.root = Path(root)
        self.blobs = self.root / "blobs"
        self.records = self.root / "undo"
        self.trash = self.root / "trash"
        self.undo_trash = self.root / "undo-trash"
        self.skip = skip or (lambda path: False)   # folders never saved or touched (Reach's own)
        self.lock = threading.Lock()                # one undo at a time
        for d in (self.root.parent, self.root, self.blobs, self.records, self.trash, self.undo_trash):
            _private_dir(d)

    # ---- blob store -------------------------------------------------------
    def _blob(self, sha: str) -> Path:
        return self.blobs / sha[:2] / sha

    def put(self, path: Path) -> str:
        h = hashlib.sha256()
        tmp = self.blobs / f".in-{uuid.uuid4().hex}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        with open(path, "rb") as src, os.fdopen(fd, "wb") as dst:
            for chunk in iter(lambda: src.read(1 << 20), b""):
                h.update(chunk)
                dst.write(chunk)
        sha = h.hexdigest()
        final = self._blob(sha)
        if final.exists():
            tmp.unlink()
        else:
            _private_dir(final.parent)
            os.replace(tmp, final)
        return sha

    def _restore_blob(self, sha: str, path: Path, mode) -> None:
        blob = self._blob(sha)
        if not blob.exists():
            raise UndoError(f"the saved copy of {path} is missing")
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.reach-restore")
        shutil.copyfile(blob, tmp)
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)

    # ---- describing things before a change -------------------------------
    def describe(self, path: Path) -> dict:
        """How a single path looks right now, with file contents saved."""
        if path.is_symlink():
            return {"type": "link", "target": os.readlink(path)}
        if not path.exists():
            return {"type": "absent"}
        if path.is_dir():
            return {"type": "dir"}
        st = path.stat()
        return {"type": "file", "sha": self.put(path), "mode": stat.S_IMODE(st.st_mode)}

    def _stat_cache(self):
        db = sqlite3.connect(str(self.root / "stat-cache.db"), timeout=30)
        db.execute("CREATE TABLE IF NOT EXISTS seen2(path TEXT PRIMARY KEY, size INT, mtime INT, ctime INT, "
                   "ino INT, sha TEXT)")
        return db

    def snapshot_tree(self, root: Path):
        """Save a whole folder. Returns (step, "") or (None, why it was skipped).

        Files already saved by an earlier snapshot (same size, time and inode) are
        not read again, so snapshotting the same project before every command is cheap.
        """
        files, dirs, links, other, skipped = {}, [], {}, [], []
        for dirpath, dirnames, filenames in os.walk(root):
            for name in list(dirnames):
                full = Path(dirpath, name)
                rel = full.relative_to(root).as_posix()
                if full.is_symlink():
                    links[rel] = os.readlink(full)
                elif name in SKIP_DIRS or self.skip(full):
                    skipped.append(rel)
                    dirnames.remove(name)
                else:
                    dirs.append(rel)
            for name in filenames:
                full = Path(dirpath, name)
                rel = full.relative_to(root).as_posix()
                st = os.lstat(full)
                if stat.S_ISLNK(st.st_mode):
                    links[rel] = os.readlink(full)
                elif not stat.S_ISREG(st.st_mode):
                    other.append(rel)
                else:
                    files[rel] = {"mode": stat.S_IMODE(st.st_mode), "_st": st}
                    if len(files) > TREE_MAX_FILES:
                        return None, f"{root} has more than {TREE_MAX_FILES} files"
        db = self._stat_cache()
        try:
            todo, new_bytes = [], 0
            for rel, meta in files.items():
                st = meta.pop("_st")
                key = str(root / rel)
                # ctime changes on every write and cannot be set back, unlike mtime.
                row = db.execute("SELECT sha FROM seen2 WHERE path=? AND size=? AND mtime=? AND ctime=? AND ino=?",
                                 (key, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino)).fetchone()
                if row and self._blob(row[0]).exists():
                    meta["sha"] = row[0]
                else:
                    todo.append((rel, key, st))
                    new_bytes += st.st_size
            if new_bytes > TREE_MAX_NEW_BYTES:
                return None, f"{root} has more than {TREE_MAX_NEW_BYTES // (1024 * 1024)} MB of new data to save"
            for rel, key, st in todo:
                try:
                    files[rel]["sha"] = sha = self.put(root / rel)
                except OSError:
                    other.append(rel)  # unreadable: leave it alone on undo
                    continue
                db.execute("INSERT OR REPLACE INTO seen2 VALUES(?,?,?,?,?,?)",
                           (key, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino, sha))
            db.commit()
        finally:
            db.close()
        files = {k: v for k, v in files.items() if "sha" in v}
        step = {"op": "tree", "root": str(root), "files": files, "dirs": dirs,
                "links": links, "other": other, "skipped": skipped}
        return step, ""

    # ---- undo records ----------------------------------------------------
    def _record_path(self, action_id) -> Path:
        return self.records / f"{int(action_id)}.json"

    def trash_path(self, action_id, path: Path) -> Path:
        kept = self.trash / str(int(action_id)) / path.name
        n = 1
        while _exists(kept):
            kept = kept.with_name(f"{path.name}.{n}")
            n += 1
        return kept

    def save(self, action_id, steps: list, note: str = "") -> None:
        """Write down how to undo an action. Done before the change, so a crash cannot lose it."""
        path = self._record_path(action_id)
        if path.exists():
            raise UndoError(f"this PC already has an undo record for #{action_id}")
        rec = {"action": int(action_id), "created": time.time(), "steps": steps,
               "note": note, "undone": False}
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(rec), encoding="utf-8")
        os.replace(tmp, path)

    def forget(self, action_id) -> None:
        """Drop the record of a change that never happened."""
        self._record_path(action_id).unlink(missing_ok=True)
        folder = self.trash / str(int(action_id))
        if folder.is_dir() and not any(folder.iterdir()):
            folder.rmdir()

    def has(self, action_id) -> bool:
        return self._record_path(action_id).exists()

    def undo(self, action_id) -> dict:
        with self.lock:
            return self._undo(action_id)

    def _undo(self, action_id) -> dict:
        path = self._record_path(action_id)
        if not path.exists():
            raise UndoError(f"there is nothing to undo for action #{action_id} on this PC")
        rec = json.loads(path.read_text(encoding="utf-8"))
        if rec.get("undone"):
            raise UndoError(f"action #{action_id} was already undone")
        aside = self.undo_trash / f"{int(action_id)}-{int(time.time())}"
        report = {"restored": [], "set_aside": [], "problems": [], "aside_folder": str(aside)}
        for step in reversed(rec["steps"]):
            try:
                getattr(self, "_undo_" + step["op"])(step, aside, report)
            except (OSError, UndoError) as exc:
                report["problems"].append(str(exc))
        if not report["problems"]:
            rec["undone"] = True
            rec["undone_at"] = time.time()
            path.write_text(json.dumps(rec), encoding="utf-8")
        return report

    def _set_aside(self, path: Path, aside: Path, report: dict) -> None:
        parts = path.absolute().parts
        anchor = parts[0].replace(":", "").strip("\\/") or "root"
        dest = aside.joinpath(anchor, *parts[1:])
        n = 1
        while _exists(dest):
            dest = dest.with_name(f"{dest.name}.{n}")
            n += 1
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(path), str(dest))
        report["set_aside"].append(str(path))

    def _put_back(self, path: Path, before: dict, aside: Path, report: dict) -> None:
        kind = before["type"]
        present = _exists(path)
        if kind == "absent":
            if present:
                self._set_aside(path, aside, report)
            return
        if kind == "file":
            if present and path.is_file() and not path.is_symlink() and _sha_of(path) == before["sha"]:
                if stat.S_IMODE(path.stat().st_mode) != before.get("mode"):
                    os.chmod(path, before["mode"])
                return
            if present:
                self._set_aside(path, aside, report)
            self._restore_blob(before["sha"], path, before.get("mode"))
        elif kind == "dir":
            if present and not (path.is_dir() and not path.is_symlink()):
                self._set_aside(path, aside, report)
            path.mkdir(parents=True, exist_ok=True)
        elif kind == "link":
            if present and not (path.is_symlink() and os.readlink(path) == before["target"]):
                self._set_aside(path, aside, report)
            if not path.is_symlink():
                path.parent.mkdir(parents=True, exist_ok=True)
                os.symlink(before["target"], path)
        report["restored"].append(str(path))

    def _undo_restore(self, step: dict, aside: Path, report: dict) -> None:
        self._put_back(Path(step["path"]), step["before"], aside, report)

    def _undo_move_back(self, step: dict, aside: Path, report: dict) -> None:
        now, home = Path(step["to"]), Path(step["from"])
        if not _exists(now):
            raise UndoError(f"{now} is gone, so it cannot be moved back to {home}")
        if _exists(home):
            self._set_aside(home, aside, report)
        home.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(now), str(home))
        report["restored"].append(str(home))

    def _undo_tree(self, step: dict, aside: Path, report: dict) -> None:
        root = Path(step["root"])
        files, links = step["files"], step.get("links", {})
        known = set(files) | set(step["dirs"]) | set(links) | set(step.get("other", []))
        root.mkdir(parents=True, exist_ok=True)
        new_things = []
        for dirpath, dirnames, filenames in os.walk(root):
            for name in list(dirnames):
                full = Path(dirpath, name)
                rel = full.relative_to(root).as_posix()
                if (name in SKIP_DIRS and not full.is_symlink()) or self.skip(full):
                    dirnames.remove(name)  # dependency, cache and Reach's own folders are left alone
                    continue
                if rel not in known and (full.is_symlink() or not self._holds_known(rel, known)):
                    new_things.append(full)
                    dirnames.remove(name)  # whole new folder goes aside in one piece
            for name in filenames:
                full = Path(dirpath, name)
                if full.relative_to(root).as_posix() not in known:
                    new_things.append(full)
        for full in new_things:
            self._set_aside(full, aside, report)
        for rel in step["dirs"]:
            folder = root / rel
            if _exists(folder) and not (folder.is_dir() and not folder.is_symlink()):
                self._set_aside(folder, aside, report)
            folder.mkdir(parents=True, exist_ok=True)
        for rel, meta in files.items():
            before = {"type": "file", "sha": meta["sha"], "mode": meta.get("mode")}
            self._put_back(root / rel, before, aside, {"restored": [], "set_aside": report["set_aside"]})
        for rel, target in links.items():
            self._put_back(root / rel, {"type": "link", "target": target}, aside,
                           {"restored": [], "set_aside": report["set_aside"]})
        report["restored"].append(str(root))

    @staticmethod
    def _holds_known(rel_dir: str, known: set) -> bool:
        prefix = rel_dir + "/"
        return any(k.startswith(prefix) for k in known)

    # ---- housekeeping ----------------------------------------------------
    def prune(self, days: float = RETENTION_DAYS) -> int:
        """Forget undo history older than `days`; returns how many records went."""
        cutoff = time.time() - days * 86400
        removed = 0
        keep_shas = set()
        for rec_path in self.records.glob("*.json"):
            try:
                rec = json.loads(rec_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if rec.get("created", 0) < cutoff:
                rec_path.unlink(missing_ok=True)
                shutil.rmtree(self.trash / str(rec.get("action")), ignore_errors=True)
                removed += 1
                continue
            for step in rec.get("steps", []):
                if step.get("op") == "restore" and step["before"].get("sha"):
                    keep_shas.add(step["before"]["sha"])
                for meta in step.get("files", {}).values():
                    keep_shas.add(meta.get("sha"))
        for folder in self.undo_trash.iterdir():
            if folder.stat().st_mtime < cutoff:
                shutil.rmtree(folder, ignore_errors=True)
        young = time.time() - 3600  # never collect a blob a running action may be about to use
        for blob in self.blobs.glob("*/*"):
            if blob.name not in keep_shas and blob.stat().st_mtime < young:
                blob.unlink(missing_ok=True)
        return removed
