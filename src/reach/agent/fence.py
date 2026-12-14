"""Is a path inside a folder? Decided by which file it is on disk, never by how it is spelled.

Comparing path text is wrong on case-insensitive disks (macOS, Windows) and with Windows
spellings such as \\\\?\\C:\\... . So every existing folder on the way up is compared by its
identity (device and inode), and only where a file system has no inode numbers by its
normalised real path.
"""
import os
from pathlib import Path


def identity(path) -> tuple | None:
    """Which file or folder this is, following links; None if it does not exist."""
    try:
        st = os.stat(path)
    except (OSError, ValueError):
        return None
    if st.st_ino:
        return ("id", st.st_dev, st.st_ino)
    return ("path", os.path.normcase(os.path.realpath(path)))


def chain(path) -> set:
    """Identities of the path itself (if it exists) and of every existing folder above it."""
    real = Path(os.path.realpath(path))
    out = set()
    for p in (real, *real.parents):
        ident = identity(p)
        if ident:
            out.add(ident)
    return out


def ids(folders) -> set:
    return {i for i in (identity(f) for f in folders) if i}


def inside(path, folders) -> bool:
    """True if `path` is one of `folders` or lies somewhere inside one of them."""
    return bool(chain(path) & ids(folders))


def holds(path, folders) -> bool:
    """True if one of `folders` lies inside `path` (so changing `path` would change it)."""
    me = identity(path)
    return me is not None and any(me in chain(f) for f in folders if identity(f))
