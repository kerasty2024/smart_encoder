"""Human-readable formatting helpers for durations, sizes, and metadata lookups."""

from collections.abc import Iterable
from datetime import timedelta
from pathlib import Path
from typing import Any


def format_timedelta(td_object: timedelta) -> str:
    """Format a `timedelta` as `HH:MM:SS`."""
    if not isinstance(td_object, timedelta):
        return "00:00:00"
    total_seconds = max(0, int(td_object.total_seconds()))
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02}"


def formatted_size(size_bytes: int | float) -> str:
    """Convert a byte count into a human-readable IEC size string."""
    size = float(max(0, size_bytes))
    if size == 0:
        return "0 B"

    units = ("B", "KB", "MB", "GB", "TB", "PB")
    factor = 1024.0
    for unit in units:
        if size < factor:
            if unit == "B":
                return f"{int(size)} {unit}"
            return f"{size:.2f} {unit}".replace(".00", "")
        size /= factor
    return f"{size:.2f} {units[-1]}".replace(".00", "")


def contains_any_extensions(file_path_obj: Path, extensions_to_check: Iterable[str]) -> bool:
    """Return True if `file_path_obj` suffix matches any extension case-insensitively."""
    normalized = {
        ext.lower() if ext.startswith(".") else f".{ext.lower()}"
        for ext in extensions_to_check
    }
    return bool(normalized) and file_path_obj.suffix.lower() in normalized


def find_key_in_dictionary(data_dict: dict[str, Any], target_key: str) -> Any | None:
    """Recursively locate the first occurrence of `target_key` in nested dicts."""
    if not isinstance(data_dict, dict):
        return None
    if target_key in data_dict:
        return data_dict[target_key]
    for value in data_dict.values():
        if isinstance(value, dict):
            found = find_key_in_dictionary(value, target_key)
            if found is not None:
                return found
    return None
