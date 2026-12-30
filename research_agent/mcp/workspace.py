"""Bounded access to files under a configured workspace."""

import os
import re
import stat
from collections.abc import Iterator
from contextlib import closing, contextmanager
from itertools import islice
from pathlib import Path, PureWindowsPath

from research_agent.diagnostics import redact

_DIRECTORY_FDS = os.open in os.supports_dir_fd and hasattr(os, "fwalk")
_DIRECTORY_FLAGS = (
    os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
)


def _is_env_file(name: str) -> bool:
    name = name.casefold()
    return name == ".env" or name.startswith(".env.")


def _workspace_path(root: Path, value: str) -> Path:
    path = Path(value)
    windows_path = PureWindowsPath(value)
    if path.anchor or windows_path.anchor or ".." in (*path.parts, *windows_path.parts):
        raise ValueError("Use a workspace-relative path without parent traversal.")
    if os.name == "nt" and any(":" in part for part in path.parts):
        raise ValueError("Use a regular workspace path.")
    if any(map(_is_env_file, path.parts)):
        raise ValueError("Workspace access to .env files is blocked.")

    resolved = (root / path).resolve(strict=True)
    if not resolved.is_relative_to(root):
        raise ValueError("The path points outside the workspace.")
    relative = resolved.relative_to(root)
    if any(map(_is_env_file, relative.parts)):
        raise ValueError("Workspace access to .env files is blocked.")
    return relative


@contextmanager
def _open_relative(root: Path, relative: Path, flags: int) -> Iterator[int]:
    # Open each component relative to its parent so replacing a checked path
    # with a symlink cannot redirect the subsequent open.
    fd = os.open(root, _DIRECTORY_FLAGS)
    try:
        for index, part in enumerate(relative.parts, start=1):
            child_flags = flags if index == len(relative.parts) else _DIRECTORY_FLAGS
            child = os.open(part, child_flags | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _workspace_files(root: Path, relative: Path) -> Iterator[Path]:
    if _DIRECTORY_FDS:
        with _open_relative(root, relative, _DIRECTORY_FLAGS) as fd:
            for folder, dirs, files, parent_fd in os.fwalk(".", dir_fd=fd):
                dirs[:] = sorted(name for name in dirs if not _is_env_file(name))
                for name in sorted(files):
                    if _is_env_file(name):
                        continue
                    try:
                        mode = os.stat(
                            name, dir_fd=parent_fd, follow_symlinks=False
                        ).st_mode
                    except FileNotFoundError:
                        continue
                    if stat.S_ISREG(mode):
                        yield relative / folder / name
    else:
        for folder, dirs, files in os.walk(root / relative):
            folder = Path(folder)
            if folder.resolve() != folder:
                dirs.clear()
                continue
            dirs[:] = sorted(name for name in dirs if not _is_env_file(name))
            for name in sorted(files):
                path = folder / name
                if not _is_env_file(name) and not path.is_symlink() and path.is_file():
                    yield path.relative_to(root)


def list_workspace_files(root: Path, subdir: str, max_entries: int) -> dict:
    relative = _workspace_path(root, subdir)
    if not (root / relative).is_dir():
        raise ValueError("The workspace path must be a directory.")
    with closing(_workspace_files(root, relative)) as paths:
        files = [path.as_posix() for path in islice(paths, max_entries + 1)]
    return {"files": files[:max_entries], "truncated": len(files) > max_entries}


def read_workspace_file(
    root: Path, path: str, max_chars: int, *, credentials: re.Pattern[str] | None = None
) -> dict:
    relative = _workspace_path(root, path)
    if not (root / relative).is_file():
        raise ValueError("The workspace path must be a regular file.")
    # Read through a possible credential that begins before the output limit.
    read_limit = max_chars + (len(credentials.pattern) if credentials else 1)
    if _DIRECTORY_FDS:
        with _open_relative(root, relative, os.O_RDONLY | os.O_NONBLOCK) as fd:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("The workspace path must be a regular file.")
            with os.fdopen(fd, encoding="utf-8", newline="", closefd=False) as stream:
                content = stream.read(read_limit)
    else:
        with (root / relative).open(encoding="utf-8", newline="") as stream:
            content = stream.read(read_limit)
    safe_content = redact(content, credentials)
    return {
        "path": relative.as_posix(),
        "content": safe_content[:max_chars],
        "truncated": len(content) == read_limit or len(safe_content) > max_chars,
    }
