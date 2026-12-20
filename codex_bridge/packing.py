"""Client-side folder packing: a folder becomes an in-memory .tar.gz."""

from __future__ import annotations

import fnmatch
import io
import os
import stat
import subprocess
import tarfile
from pathlib import Path

SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache",
             ".pytest_cache", "dist", "build"}
SKIP_FILES = {"Thumbs.db", "desktop.ini"}
SKIP_PATTERNS = ("*.pyc",)
FILE_ATTRIBUTE_REPARSE_POINT = 0x400


def exclude_patterns() -> list[str]:
    """The skip lists above as gitignore patterns (they match at any depth)."""
    return ([f"{d}/" for d in sorted(SKIP_DIRS - {".git"})] + sorted(SKIP_FILES)
            + list(SKIP_PATTERNS))


class PackError(Exception):
    pass


def is_link(path: str | Path) -> bool:
    """True for symlinks and junctions (any reparse point)."""
    try:
        st = os.lstat(path)
    except OSError:
        return True
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0)
                                            & FILE_ATTRIBUTE_REPARSE_POINT)


def _git_files(root: Path) -> list[str] | None:
    """Tracked and untracked-but-not-ignored files, or None if not a git work tree."""
    try:
        inside = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], cwd=root,
                                capture_output=True, text=True)
        if inside.returncode != 0 or inside.stdout.strip() != "true":
            return None
        out = subprocess.run(["git", "-c", "core.quotepath=false", "ls-files", "-co",
                              "--exclude-standard", "-z"], cwd=root, capture_output=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        return None
    return [p for p in out.stdout.decode("utf-8", "surrogateescape").split("\0") if p]


def _walk_files(root: Path) -> list[str]:
    files = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames
                             if d not in SKIP_DIRS and not is_link(os.path.join(dirpath, d)))
        rel_dir = Path(dirpath).relative_to(root)
        for name in sorted(filenames):
            if name in SKIP_FILES or any(fnmatch.fnmatch(name, p) for p in SKIP_PATTERNS):
                continue
            files.append((rel_dir / name).as_posix())
    return files


def list_files(root: Path) -> list[str]:
    files = _git_files(root)
    if not files:  # not a work tree, or one whose ignore rules hide everything here
        files = _walk_files(root)
    keep = []
    for rel in files:
        full = root / rel
        if any(part in (".git",) for part in Path(rel).parts):
            continue
        # skip links, and anything under a linked folder
        if is_link(full) or not full.is_file() or any(
                is_link(root / Path(*Path(rel).parts[:i])) for i in range(1, len(Path(rel).parts))):
            continue
        keep.append(rel)
    return keep


def pack(root: str | Path, max_bytes: int | None = None) -> tuple[bytes, int]:
    """Pack `root` into a .tar.gz with relative `/` paths; bytes are stored as-is."""
    root = Path(root).resolve()
    if not root.is_dir():
        raise PackError(f"{root} is not a folder")
    files = list_files(root)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for rel in files:
            full = root / rel
            st = full.stat()
            info = tarfile.TarInfo(rel)
            info.size = st.st_size
            info.mtime = int(st.st_mtime)
            info.mode = 0o644
            with open(full, "rb") as f:
                tar.addfile(info, f)
            if max_bytes is not None and buf.tell() > max_bytes:
                raise PackError(f"{root} packs to more than {max_bytes // (1024 * 1024)} MB, "
                                "the server's upload limit")
    data = buf.getvalue()
    if max_bytes is not None and len(data) > max_bytes:
        raise PackError(f"{root} packs to more than {max_bytes // (1024 * 1024)} MB, "
                        "the server's upload limit")
    return data, len(files)
