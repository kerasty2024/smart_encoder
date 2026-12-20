"""Abstract base encoder orchestrating state, verification, atomic finalize, and logs."""

import os
import platform
import shutil
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from loguru import logger

from ..config.common import (
    MAX_ENCODE_RETRIES,
    JobStatus,
    get_error_dirs,
)
from ..domain.exceptions import (
    EncodingException,
    PreprocessingException,
    SkippedFileException,
)
from ..domain.media import MediaFile
from ..domain.temp_models import EncodeInfo
from ..utils.ffmpeg_utils import probe_output_file
from ..utils.format_utils import format_timedelta, formatted_size
from ..utils.io_utils import format_cmd_for_log
from .logging_service import ErrorLog, SuccessLog
from .preprocessing_service import PreEncoder


class Encoder:
    """Shared lifecycle for video, mobile, and audio encoders."""

    pre_encoder: PreEncoder | None = None
    encode_start_datetime: datetime
    encode_end_datetime: datetime
    encode_time: timedelta
    total_time: timedelta
    encoder_codec_name: str = ""
    crf: float | None = None
    encoded_dir: Path
    encoded_file: Path
    encoded_size: int = 0
    renamed_original_file: Path | None = None
    success_log: SuccessLog | None = None
    encode_info: EncodeInfo
    encode_cmd_list: list[str]

    def __init__(self, media_file: MediaFile, args: Any, project_dir: Path | None = None):
        self.original_media_file = media_file
        self.args = args
        self.project_dir = (project_dir or media_file.project_dir).resolve()
        self.no_error = True

        error_dirs = get_error_dirs(self.project_dir)
        self.error_dir_base = error_dirs.base
        self.current_error_output_path: Path | None = None
        self.success_log_dir_base = self.project_dir
        self.encoded_comment_text = ""
        self.encode_cmd_list = []
        self.encoded_raw_files_target_dir: Path | None = None
        self.keep_mtime = bool(getattr(args, "keep_mtime", False))

    def _staging_path_for(self, final_path: Path) -> Path:
        """Return a sibling temp path so `Path.replace()` is always atomic on the same volume."""
        return final_path.with_name(f"{final_path.stem}.part{final_path.suffix}")

    def _finalize_encoded_output(
        self,
        staging_path: Path,
        final_path: Path,
        *,
        require_video: bool = True,
        require_audio: bool = False,
    ) -> tuple[bool, str]:
        """Verify staging output via `ffprobe` and atomically rename to `final_path`."""
        ok, reason = probe_output_file(
            self.original_media_file.duration,
            staging_path,
            require_video=require_video,
            require_audio=require_audio,
        )
        if not ok:
            staging_path.unlink(missing_ok=True)
            return False, reason

        try:
            staging_path.replace(final_path)
        except OSError as exc:
            staging_path.unlink(missing_ok=True)
            return False, f"Atomic finalize failed: {exc}"

        if self.keep_mtime and final_path.exists():
            try:
                now_ts = datetime.now().astimezone().timestamp()
                src_mtime = self.original_media_file.path.stat().st_mtime
                os.utime(final_path, (now_ts, src_mtime))
            except OSError as utime_err:
                logger.warning(f"Could not preserve mtime for {final_path.name}: {utime_err}")

        self.encoded_size = final_path.stat().st_size
        return True, "OK"

    def start(self) -> None:
        if not hasattr(self, "encode_info") or not self.encode_info:
            default_storage = (
                self.project_dir / ".smart_encoder_cache" / self.original_media_file.md5[:2]
            )
            default_storage.mkdir(parents=True, exist_ok=True)
            self.encode_info = EncodeInfo(self.original_media_file.md5, storage_dir=default_storage)
            if not self.encode_info.load():
                self.encode_info.dump(
                    status=JobStatus.PENDING,
                    ori_video_path=str(self.original_media_file.path),
                )

        if not hasattr(self, "encoded_dir") or not self.encoded_dir:
            self.encode_info.dump(
                status=JobStatus.ERROR_PERMANENT,
                last_error_message="Internal error: encoded_dir not set.",
            )
            self.no_error = False
            self.post_actions()
            return
        self.encoded_dir.mkdir(parents=True, exist_ok=True)

        if self.encode_info.status == JobStatus.COMPLETED:
            self.no_error = True
            if self.encode_info.temp_output_path:
                self.encoded_file = Path(self.encode_info.temp_output_path)
                if self.encoded_file.exists():
                    self.encoded_size = self.encoded_file.stat().st_size
            self.encode_time = getattr(self, "encode_time", timedelta(0))
            self.total_time = getattr(self, "total_time", timedelta(0))
            if not hasattr(self, "encode_end_datetime"):
                self.encode_end_datetime = (
                    datetime.fromisoformat(self.encode_info.last_updated)
                    if self.encode_info.last_updated
                    else datetime.now().astimezone()
                )
            self.write_success_log()
            self.post_actions()
            return

        if self.encode_info.status == JobStatus.SKIPPED:
            self.no_error = True
            if self.pre_encoder and self.pre_encoder.renamed_file_on_skip_or_error:
                self.renamed_original_file = self.pre_encoder.renamed_file_on_skip_or_error
            self.post_actions()
            return

        if self.encode_info.status == JobStatus.ERROR_PERMANENT:
            self.no_error = False
            self.post_actions()
            return

        if self.pre_encoder:
            try:
                if self.encode_info.status not in {
                    JobStatus.PREPROCESSING_DONE,
                    JobStatus.ENCODING_FFMPEG_STARTED,
                }:
                    self.pre_encoder.start()
                else:
                    self.pre_encoder._restore_from_state()

                if (
                    self.pre_encoder.renamed_file_on_skip_or_error
                    and self.pre_encoder.renamed_file_on_skip_or_error.exists()
                    and self.pre_encoder.renamed_file_on_skip_or_error.resolve()
                    != self.original_media_file.path.resolve()
                ):
                    self.renamed_original_file = self.pre_encoder.renamed_file_on_skip_or_error
                    self.no_error = self.encode_info.status == JobStatus.SKIPPED
                    self.post_actions()
                    return

                if self.encode_info.status in {
                    JobStatus.PREPROCESSING_DONE,
                    JobStatus.ENCODING_FFMPEG_STARTED,
                }:
                    self.encoder_codec_name = self.encode_info.encoder
                    self.crf = self.encode_info.crf
            except SkippedFileException as exc:
                logger.info(f"Skipped by pre-encoder: {self.original_media_file.filename} - {exc}")
                if self.pre_encoder.renamed_file_on_skip_or_error:
                    self.renamed_original_file = self.pre_encoder.renamed_file_on_skip_or_error
                self.no_error = True
                self.post_actions()
                return
            except PreprocessingException as exc:
                logger.error(f"Pre-processing error for {self.original_media_file.filename}: {exc}")
                self.no_error = False
                if self.pre_encoder.renamed_file_on_skip_or_error:
                    self.current_error_output_path = self.pre_encoder.renamed_file_on_skip_or_error
                self.post_actions()
                return
            except Exception as exc:
                logger.error(
                    f"Unexpected pre-encoding error for {self.original_media_file.filename}: {exc}",
                    exc_info=True,
                )
                self.no_error = False
                if self.pre_encoder and self.pre_encoder.renamed_file_on_skip_or_error:
                    self.current_error_output_path = self.pre_encoder.renamed_file_on_skip_or_error
                self.post_actions()
                return

        if self.no_error and self.encode_info.status not in {
            JobStatus.COMPLETED,
            JobStatus.SKIPPED,
            JobStatus.ERROR_PERMANENT,
        }:
            self._perform_encode()

        self.post_actions()

    def _perform_encode(self) -> None:
        if (
            self.encode_info.status == JobStatus.ENCODING_FFMPEG_STARTED
            or (
                self.encode_info.status == JobStatus.ERROR_RETRYABLE
                and self.encode_info.ffmpeg_command
            )
        ) and self.encode_info.temp_output_path:
            stale_path = Path(self.encode_info.temp_output_path)
            stale_path.unlink(missing_ok=True)
            self._staging_path_for(stale_path).unlink(missing_ok=True)

        self.encode_start_datetime = datetime.now().astimezone()
        logger.info(f"Encoding started: {self.original_media_file.path.name}")
        self.no_error = True

        try:
            self.encode()
        except EncodingException as exc:
            logger.error(f"EncodingException for {self.original_media_file.filename}: {exc}")
            return
        except Exception as exc:
            logger.error(
                f"Unexpected encode error for {self.original_media_file.filename}: {exc}",
                exc_info=True,
            )
            self.no_error = False
            self.encode_info.dump(
                status=JobStatus.ERROR_RETRYABLE,
                last_error_message=f"Unexpected encode error: {exc}",
                increment_retry_count=True,
            )
            return

        if self.no_error:
            self.encode_end_datetime = datetime.now().astimezone()
            self.encode_time = self.encode_end_datetime - self.encode_start_datetime

            pre_time = timedelta(0)
            if self.pre_encoder and self.pre_encoder.crf_checking_time:
                pre_time = self.pre_encoder.crf_checking_time
            elif (
                self.encode_info.pre_encoder_data
                and self.encode_info.pre_encoder_data.get("crf_checking_time_seconds") is not None
            ):
                pre_time = timedelta(
                    seconds=float(self.encode_info.pre_encoder_data["crf_checking_time_seconds"])
                )

            self.total_time = pre_time + self.encode_time
            self.encode_info.dump(
                status=JobStatus.COMPLETED,
                temp_output_path=str(self.encoded_file),
            )
            self.write_success_log()

    def failed_action(
        self,
        res_stdout: str,
        res_stderr: str,
        return_code: int,
        is_retryable_error: bool = True,
    ) -> None:
        self.no_error = False
        short_msg = f"ffmpeg failed (rc={return_code})"

        error_file_dir = (
            self.error_dir_base / f"ffmpeg_rc_{return_code}" / self.original_media_file.relative_dir
        )
        error_log = ErrorLog(error_file_dir)
        cmd_str = format_cmd_for_log(self.encode_cmd_list) if self.encode_cmd_list else "N/A"
        error_log.write(
            f"Failed command: {cmd_str}",
            f"Original file: {self.original_media_file.path}",
            f"MD5: {self.original_media_file.md5}",
            f"Streams: video={len(self.original_media_file.video_streams)}, audio={len(self.original_media_file.audio_streams)}",
            f"Stdout: {res_stdout}",
            f"Stderr: {res_stderr}",
        )

        # Keep full stderr in error.txt, but show the tail in console logs so root errors stay visible.
        stderr_lines = res_stderr.splitlines()
        max_log_lines = 40
        max_log_chars = 4000
        if len(stderr_lines) > max_log_lines or len(res_stderr) > max_log_chars:
            stderr_preview = "\n".join(stderr_lines[-max_log_lines:])[-max_log_chars:]
            stderr_summary = (
                f"... (truncated; full output saved to {error_log.log_file_path})\n"
                f"{stderr_preview}"
            )
        else:
            stderr_summary = res_stderr

        logger.error(
            f"{short_msg} for {self.original_media_file.path} "
            f"(encoder={self.encoder_codec_name}):\n{stderr_summary}"
        )

        if is_retryable_error and self.encode_info.retry_count < MAX_ENCODE_RETRIES:
            self.encode_info.dump(
                status=JobStatus.ERROR_RETRYABLE,
                last_error_message=short_msg,
                increment_retry_count=True,
            )
            logger.warning(
                f"Marked {self.original_media_file.filename} retryable ({self.encode_info.retry_count}/{MAX_ENCODE_RETRIES})."
            )
        else:
            reason = (
                short_msg
                if not is_retryable_error
                else f"Max retries ({MAX_ENCODE_RETRIES}) reached. Last error: {short_msg}"
            )
            self.encode_info.dump(status=JobStatus.ERROR_PERMANENT, last_error_message=reason)
            perm_dir = self.error_dir_base / "ffmpeg_permanent_error" / self.original_media_file.relative_dir
            perm_dir.mkdir(parents=True, exist_ok=True)
            target_path = perm_dir / self.original_media_file.filename
            if self.original_media_file.path.exists() and self.original_media_file.path.resolve() != target_path.resolve():
                try:
                    shutil.move(str(self.original_media_file.path), str(target_path))
                    self.current_error_output_path = target_path
                except OSError as exc:
                    logger.error(f"Could not move permanently failed file {target_path}: {exc}")

        if hasattr(self, "encoded_file") and self.encoded_file:
            self.encoded_file.unlink(missing_ok=True)
            self._staging_path_for(self.encoded_file).unlink(missing_ok=True)

    def write_success_log(
        self,
        log_date_in_filename: bool = True,
        update_dic: dict[str, Any] | None = None,
    ) -> None:
        if self.encode_info.status != JobStatus.COMPLETED:
            return
        if not hasattr(self, "encoded_file") or not self.encoded_file.exists():
            self.encode_info.dump(
                status=JobStatus.ERROR_PERMANENT,
                last_error_message="Encoded file missing after completion.",
            )
            return

        if not self.encoded_size:
            self.encoded_size = self.encoded_file.stat().st_size
        if not hasattr(self, "encode_end_datetime"):
            self.encode_end_datetime = (
                datetime.fromisoformat(self.encode_info.last_updated)
                if self.encode_info.last_updated
                else datetime.now().astimezone()
            )
        total_time = getattr(self, "total_time", timedelta(0))
        encode_time = getattr(self, "encode_time", timedelta(0))

        log_dict: dict[str, Any] = {
            "index": 0,
            "input_file": str(self.original_media_file.path),
            "source_file_md5": self.original_media_file.md5,
            "source_file_sha256": self.original_media_file.sha256,
            "encoder_codec": self.encoder_codec_name or self.encode_info.encoder or "N/A",
            "crf": self.crf if self.crf is not None else self.encode_info.crf,
            "file_duration_seconds": self.original_media_file.duration,
            "file_duration_formatted": format_timedelta(
                timedelta(seconds=self.original_media_file.duration)
            ),
            "total_elapsed_time_formatted": format_timedelta(total_time),
            "encode_time_formatted": format_timedelta(encode_time),
            "encode_efficiency_factor": (
                round(encode_time.total_seconds() / self.original_media_file.duration, 2)
                if self.original_media_file.duration > 0 and encode_time.total_seconds() > 0
                else "N/A"
            ),
            "encoded_size_bytes": self.encoded_size,
            "encoded_size_formatted": formatted_size(self.encoded_size),
            "original_size_bytes": self.original_media_file.size,
            "original_size_formatted": formatted_size(self.original_media_file.size),
            "size_ratio_percent": (
                round((self.encoded_size / self.original_media_file.size) * 100, 2)
                if self.original_media_file.size > 0
                else "N/A"
            ),
            "ended_datetime": self.encode_end_datetime.strftime("%Y%m%d_%H:%M:%S"),
            "encoded_file_path": str(self.encoded_file.resolve()),
            "processor_info": platform.processor(),
            "platform_info": platform.platform(),
        }
        if update_dic:
            log_dict.update(update_dic)

        log_dir = getattr(self, "success_log_output_dir", self.success_log_dir_base)
        self.success_log = SuccessLog(log_dir, use_dated_filename=log_date_in_filename)
        self.success_log.write(log_dict)

    def encode(self) -> None:
        raise NotImplementedError("Subclasses must implement encode().")

    def _move_original_raw_file(self) -> None:
        if self.encode_info.status != JobStatus.COMPLETED or not self.encoded_raw_files_target_dir:
            return
        if not self.original_media_file.path.exists():
            return

        self.encoded_raw_files_target_dir.mkdir(parents=True, exist_ok=True)
        target_path = self.encoded_raw_files_target_dir / self.original_media_file.filename
        if target_path.resolve() == self.original_media_file.path.resolve():
            return

        try:
            if target_path.exists():
                orig_size = self.original_media_file.path.stat().st_size
                existing_size = target_path.stat().st_size
                if orig_size > existing_size:
                    target_path.unlink()
                    shutil.move(str(self.original_media_file.path), str(target_path))
                else:
                    self.original_media_file.path.unlink()
            else:
                shutil.move(str(self.original_media_file.path), str(target_path))
            self.renamed_original_file = target_path
        except OSError as exc:
            logger.error(f"Error moving raw file {self.original_media_file.filename} -> {target_path}: {exc}")

    def post_actions(self) -> None:
        if self.encode_info.status in {
            JobStatus.COMPLETED,
            JobStatus.SKIPPED,
            JobStatus.ERROR_PERMANENT,
        }:
            self.encode_info.remove_file()

        if (
            self.renamed_original_file
            and self.renamed_original_file.exists()
            and self.renamed_original_file.resolve() != self.original_media_file.path.resolve()
        ):
            return
        if self.current_error_output_path and self.current_error_output_path.exists():
            return

        if self.encode_info.status == JobStatus.COMPLETED:
            if getattr(self.args, "move_raw_file", False):
                self._move_original_raw_file()
            final_path = Path(self.encode_info.temp_output_path) if self.encode_info.temp_output_path else getattr(self, "encoded_file", None)
            final_size = final_path.stat().st_size if final_path and final_path.exists() else self.encoded_size
            ratio = (
                (final_size / self.original_media_file.size * 100)
                if self.original_media_file.size > 0 and final_size > 0
                else 0.0
            )
            logger.success(
                f"Completed: {self.original_media_file.path.name}, "
                f"time: {format_timedelta(getattr(self, 'total_time', timedelta(0)))}, "
                f"{formatted_size(self.original_media_file.size)} -> {formatted_size(final_size)} "
                f"({ratio:.0f}%) Output: {final_path.name if final_path else 'N/A'}"
            )
        elif self.encode_info.status == JobStatus.ERROR_RETRYABLE:
            logger.warning(
                f"Finished {self.original_media_file.path.name} (retryable {self.encode_info.retry_count}/{MAX_ENCODE_RETRIES}): "
                f"{self.encode_info.last_error_message}"
            )
        elif self.encode_info.status == JobStatus.ERROR_PERMANENT:
            logger.error(
                f"Finished {self.original_media_file.path.name} (permanent error): "
                f"{self.encode_info.last_error_message}"
            )

    def _set_metadata_comment(self) -> None:
        raise NotImplementedError("Subclasses must implement _set_metadata_comment().")
