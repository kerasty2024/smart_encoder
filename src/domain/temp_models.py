"""Persistent per-file job state tracker stored as atomic YAML."""

from datetime import datetime
from pathlib import Path
from typing import Any

import yaml
from loguru import logger

from ..config.common import JobStatus
from ..utils.io_utils import atomic_write_yaml


class EncodeInfo:
    """Track resumable encoding state for a single media file keyed by MD5 hash."""

    def __init__(
        self,
        file_hash: str,
        encoder: str = "",
        crf: float = 0.0,
        storage_dir: Path | None = None,
    ):
        if not file_hash:
            raise ValueError("file_hash cannot be empty for EncodeInfo.")
        self.file_hash = file_hash
        self.encoder = encoder
        self.crf: float = float(crf)
        self.storage_dir = (storage_dir or Path()).resolve()
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.storage_dir / f"{self.file_hash}.progress.yaml"
        self.ori_video_path: str | None = None

        self.status: str = JobStatus.PENDING
        self.ffmpeg_command: str | None = None
        self.temp_output_path: str | None = None
        self.last_error_message: str | None = None
        self.retry_count: int = 0
        self.last_updated: str | None = datetime.now().astimezone().isoformat()
        self.pre_encoder_data: dict[str, Any] | None = None

    def dump(
        self,
        status: str | None = None,
        encoder: str | None = None,
        crf: float | None = None,
        ori_video_path: str | None = None,
        ffmpeg_command: str | None = None,
        temp_output_path: str | None = None,
        last_error_message: str | None = None,
        increment_retry_count: bool = False,
        pre_encoder_data: dict[str, Any] | None = None,
    ) -> None:
        """Update fields and persist state atomically via `Path.replace()`."""
        if status:
            self.status = str(status)
        if encoder:
            self.encoder = encoder
        if crf is not None:
            self.crf = float(crf)
        if ori_video_path:
            self.ori_video_path = ori_video_path
        if ffmpeg_command:
            self.ffmpeg_command = ffmpeg_command
        if temp_output_path:
            self.temp_output_path = temp_output_path
        if last_error_message:
            self.last_error_message = last_error_message
        if increment_retry_count:
            self.retry_count += 1
        if pre_encoder_data is not None:
            self.pre_encoder_data = pre_encoder_data

        self.last_updated = datetime.now().astimezone().isoformat()

        dump_dict: dict[str, Any] = {
            "file_hash": self.file_hash,
            "ori_video_path": self.ori_video_path,
            "status": self.status,
            "encoder": self.encoder,
            "crf": self.crf,
            "ffmpeg_command": self.ffmpeg_command,
            "temp_output_path": self.temp_output_path,
            "last_error_message": self.last_error_message,
            "retry_count": self.retry_count,
            "last_updated": self.last_updated,
            "pre_encoder_data": self.pre_encoder_data,
        }

        try:
            atomic_write_yaml(self.path, dump_dict, default_flow_style=False, width=220)
        except Exception as exc:
            logger.error(f"Failed to write EncodeInfo to {self.path}: {exc}")

    def load(self) -> bool:
        """Load persisted job state if present."""
        if not self.path.is_file():
            return False
        try:
            obj_dict = yaml.safe_load(self.path.read_text(encoding="utf-8"))
            if not isinstance(obj_dict, dict):
                return False
            self.ori_video_path = obj_dict.get("ori_video_path")
            self.status = str(obj_dict.get("status", JobStatus.PENDING))
            self.encoder = str(obj_dict.get("encoder", ""))
            self.crf = float(obj_dict.get("crf", 0.0))
            self.ffmpeg_command = obj_dict.get("ffmpeg_command")
            self.temp_output_path = obj_dict.get("temp_output_path")
            self.last_error_message = obj_dict.get("last_error_message")
            self.retry_count = int(obj_dict.get("retry_count", 0))
            self.last_updated = obj_dict.get("last_updated")
            self.pre_encoder_data = obj_dict.get("pre_encoder_data")
            return True
        except Exception as exc:
            logger.warning(f"Failed loading EncodeInfo from {self.path}: {exc}")
            return False

    def remove_file(self) -> None:
        """Remove the progress file once a job reaches a terminal state."""
        try:
            self.path.unlink(missing_ok=True)
        except OSError as exc:
            logger.error(f"Error removing EncodeInfo file {self.path}: {exc}")
