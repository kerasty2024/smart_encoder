"""Structured error and success logging services with atomic writes and file locking."""

import random
import re
import string
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml
from loguru import logger

from ..config.common import (
    COMPLETED_LOG_FILE_NAME,
    DEFAULT_SUCCESS_LOG_YAML,
    SUCCESS_LOG_RANDOM_LENGTH,
)
from ..utils.io_utils import append_text_locked, atomic_write_yaml


class Log:
    """Base log handler responsible for resolving log directories."""

    linesep_marker: str = "=" * 50

    def __init__(self, log_base_path: Path):
        self.log_file_path: Path
        if log_base_path.is_dir():
            self.log_dir: Path = log_base_path.resolve()
        else:
            self.log_dir = (
                log_base_path.parent.resolve()
                if log_base_path.suffix
                else log_base_path.resolve()
            )
        self.log_dir.mkdir(parents=True, exist_ok=True)

    def write(self, *args: Any) -> None:
        raise NotImplementedError("Subclasses must implement write().")

    @staticmethod
    def generate_random_string(length: int = SUCCESS_LOG_RANDOM_LENGTH) -> str:
        return "".join(random.choices(string.ascii_uppercase + string.digits, k=length))


class ErrorLog(Log):
    """Append-only human-readable error log with cross-process locking."""

    DEFAULT_ERROR_FILENAME = "error.txt"

    def __init__(self, error_log_dir: Path, filename: str = DEFAULT_ERROR_FILENAME):
        super().__init__(error_log_dir)
        self.log_file_path = self.log_dir / filename

    def write(self, *error_messages: str) -> None:
        if not error_messages:
            return
        content = "\n".join(error_messages) + "\n" + self.linesep_marker + "\n"
        try:
            append_text_locked(self.log_file_path, content)
        except Exception as exc:
            logger.error(f"Failed writing error log {self.log_file_path}: {exc}")
            for msg in error_messages:
                logger.error(f"  - {msg}")


class SuccessLog(Log):
    """Structured YAML success logs aggregated atomically into `combined_log.yaml`."""

    def __init__(self, success_log_dir: Path, use_dated_filename: bool = True):
        super().__init__(success_log_dir)
        if use_dated_filename:
            date_str = datetime.now().astimezone().strftime("%Y%m%d")
            log_filename = f"log_{date_str}_{self.generate_random_string()}.yaml"
        else:
            log_filename = DEFAULT_SUCCESS_LOG_YAML
        self.log_file_path = self.log_dir / log_filename
        self.log_entries: list[dict[str, Any]] = []

    def write(self, new_log_entry: dict[str, Any]) -> None:
        if not isinstance(new_log_entry, dict):
            logger.error("SuccessLog.write expects a dictionary entry.")
            return

        if self.log_file_path.is_file():
            try:
                loaded = yaml.safe_load(self.log_file_path.read_text(encoding="utf-8"))
                self.log_entries = loaded if isinstance(loaded, list) else []
            except Exception as exc:
                logger.error(f"Error reading success log {self.log_file_path}: {exc}; resetting.")
                self.log_entries = []

        max_index = max(
            (int(entry.get("index", 0)) for entry in self.log_entries if isinstance(entry, dict)),
            default=0,
        )
        new_log_entry["index"] = max_index + 1
        self.log_entries.append(new_log_entry)

        try:
            atomic_write_yaml(self.log_file_path, self.log_entries, indent=4, width=220)
        except Exception as exc:
            logger.error(f"Failed writing success log {self.log_file_path}: {exc}")

    @classmethod
    def generate_combined_log_yaml(cls, root_scan_dir: Path) -> None:
        """Merge temporary and daily success logs atomically into `combined_log.yaml`."""
        if not root_scan_dir or not root_scan_dir.is_dir():
            logger.error(f"Invalid root scan directory for combined log: {root_scan_dir}")
            return

        all_entries: list[dict[str, Any]] = []
        parent_dirs = {p.parent for p in root_scan_dir.rglob("log_????????_*.yaml")}

        for log_dir in parent_dirs:
            logs_by_date: dict[str, list[Path]] = {}
            for tmp_log in log_dir.glob("log_????????_*.yaml"):
                match = re.search(r"log_(\d{8})_", tmp_log.name)
                if match:
                    logs_by_date.setdefault(match.group(1), []).append(tmp_log)

            for date_str, files_for_date in logs_by_date.items():
                date_entries: list[dict[str, Any]] = []
                consumed: list[Path] = []
                for log_path in files_for_date:
                    try:
                        loaded = yaml.safe_load(log_path.read_text(encoding="utf-8"))
                        if isinstance(loaded, list):
                            date_entries.extend(loaded)
                        consumed.append(log_path)
                    except Exception as exc:
                        logger.error(f"Error reading temporary log {log_path}: {exc}")

                if date_entries:
                    daily_path = log_dir / f"log_{date_str}.yaml"
                    existing: list[dict[str, Any]] = []
                    if daily_path.is_file():
                        try:
                            loaded_daily = yaml.safe_load(daily_path.read_text(encoding="utf-8"))
                            if isinstance(loaded_daily, list):
                                existing = loaded_daily
                        except Exception as exc:
                            logger.error(f"Error reading daily log {daily_path}: {exc}")
                    try:
                        atomic_write_yaml(daily_path, existing + date_entries, indent=4, width=220)
                        for log_path in consumed:
                            log_path.unlink(missing_ok=True)
                    except Exception as exc:
                        logger.error(f"Error writing daily log {daily_path}: {exc}")

        consumed_daily: list[Path] = []
        for daily_log in root_scan_dir.rglob("log_????????.yaml"):
            try:
                loaded = yaml.safe_load(daily_log.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    all_entries.extend(loaded)
                consumed_daily.append(daily_log)
            except Exception as exc:
                logger.error(f"Error reading daily log {daily_log}: {exc}")

        if not all_entries:
            logger.debug("No new log entries found to combine.")
            return

        combined_path = root_scan_dir / COMPLETED_LOG_FILE_NAME
        if combined_path.is_file():
            try:
                existing_combined = yaml.safe_load(combined_path.read_text(encoding="utf-8"))
                if isinstance(existing_combined, list):
                    all_entries.extend(existing_combined)
            except Exception as exc:
                logger.error(f"Error reading master log {combined_path}: {exc}")

        sortable = [e for e in all_entries if isinstance(e, dict) and "ended_datetime" in e]
        unsortable = [e for e in all_entries if not (isinstance(e, dict) and "ended_datetime" in e)]
        sortable.sort(key=lambda item: str(item.get("ended_datetime", "")))
        final_entries = sortable + unsortable
        for idx, entry in enumerate(final_entries, start=1):
            if isinstance(entry, dict):
                entry["index"] = idx

        try:
            atomic_write_yaml(combined_path, final_entries, indent=4, width=220)
            for daily_log in consumed_daily:
                daily_log.unlink(missing_ok=True)
            logger.info(f"Updated combined log {combined_path} ({len(final_entries)} entries).")
        except Exception as exc:
            logger.error(f"Failed writing combined log {combined_path}: {exc}")
