"""Cross-platform atomic file writes, locked appends, and filename helpers."""

import os
import re
import shlex
import subprocess
import tempfile
from collections.abc import Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import yaml
from loguru import logger

_QB_SUFFIX_PATTERN = re.compile(r"\.!qb", flags=re.IGNORECASE)


def strip_qb_from_name(filename: str) -> str:
    """Remove all case-insensitive `.!qb` markers from a filename."""
    cleaned = _QB_SUFFIX_PATTERN.sub("", filename)
    return cleaned if cleaned else filename


def has_qb_marker(filename: str) -> bool:
    """Return True if the filename contains a `.!qb` marker."""
    return bool(_QB_SUFFIX_PATTERN.search(filename))


def format_cmd_for_log(cmd_list: Sequence[str]) -> str:
    """Render an argument list as a readable, shell-quoted command string."""
    if not cmd_list:
        return ""
    if os.name == "nt":
        return subprocess.list2cmdline(list(cmd_list))
    return shlex.join(cmd_list)


def format_crf(crf: int | float) -> str:
    """Format CRF cleanly, omitting `.0` for integer values."""
    value = float(crf)
    if value.is_integer():
        return str(int(value))
    return f"{value:.2f}".rstrip("0").rstrip(".")


def safe_int(value: Any, default: int = 0) -> int:
    """Parse an integer safely from ffprobe fields that may be `'N/A'` or `None`."""
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return default


def atomic_write_text(path: Path, content: str, encoding: str = "utf-8") -> None:
    """Write text atomically using a sibling temp file and `Path.replace()`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding=encoding) as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        tmp_path.replace(path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def atomic_write_yaml(
    path: Path,
    data: Any,
    *,
    default_flow_style: bool = False,
    sort_keys: bool = False,
    allow_unicode: bool = True,
    indent: int = 4,
    width: int = 220,
) -> None:
    """Serialize YAML and write it atomically via `Path.replace()`."""
    serialized = yaml.safe_dump(
        data,
        default_flow_style=default_flow_style,
        sort_keys=sort_keys,
        allow_unicode=allow_unicode,
        indent=indent,
        width=width,
    )
    atomic_write_text(path, serialized)


@contextmanager
def _exclusive_file_lock(lock_path: Path):
    """Acquire an advisory exclusive lock for cross-process appends."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as lock_file:
        if os.name == "nt":
            import msvcrt

            lock_file.seek(0)
            try:
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
                locked = True
            except OSError:
                locked = False
            try:
                yield
            finally:
                if locked:
                    try:
                        lock_file.seek(0)
                        msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
        else:
            import fcntl

            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def append_text_locked(path: Path, content: str, encoding: str = "utf-8") -> None:
    """Append text safely across concurrent worker processes."""
    lock_path = path.with_suffix(f"{path.suffix}.lock")
    try:
        with _exclusive_file_lock(lock_path), path.open("a", encoding=encoding) as handle:
            handle.write(content)
            handle.flush()
    except OSError as exc:
        logger.warning(f"Locked append failed for {path} ({exc}); falling back to direct append.")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding=encoding) as handle:
            handle.write(content)
