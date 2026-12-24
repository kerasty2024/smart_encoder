"""Encoding pipeline orchestrators for standard AV1 and mobile profiles."""

import argparse
import concurrent.futures
import multiprocessing
import random
import shutil
import traceback
from pathlib import Path
from typing import Any

from loguru import logger

from ..config.audio import (
    AUDIO_ENCODED_RAW_DIR_NAME,
    AUDIO_ENCODED_ROOT_DIR_NAME,
)
from ..config.common import MAX_ENCODE_RETRIES, JobStatus, ProcessPriority, get_error_dirs
from ..config.video import (
    COMPLETED_RAW_DIR_NAME,
    OUTPUT_DIR_IPHONE_NAME,
    VIDEO_OUT_DIR_NAME,
    get_profile,
)
from ..domain.exceptions import MediaFileException, NoDurationFoundException
from ..domain.media import MediaFile
from ..domain.temp_models import EncodeInfo
from ..services.encoding_service import (
    AudioEncoder,
    Encoder,
    PhoneVideoEncoder,
    VideoEncoder,
)
from ..services.file_processing_service import (
    ProcessAudioFiles,
    ProcessFiles,
    ProcessPhoneFiles,
    ProcessVideoFiles,
    cleanup_empty_error_dirs,
)
from ..services.logging_service import SuccessLog
from ..utils.ffmpeg_utils import set_subprocess_priority, set_whisper_shared_lock


def _init_worker(whisper_lock: Any, priority: str = ProcessPriority.IDLE.value) -> None:
    """Install the shared cross-process lock and subprocess priority inside workers."""
    set_whisper_shared_lock(whisper_lock)
    set_subprocess_priority(priority)


class BaseEncodeStarter:
    """Abstract base class coordinating file discovery, multiprocessing, and cleanup."""

    encoder_instance: Encoder | None = None
    process_files_handler: ProcessFiles | None = None
    encoded_dir: Path

    def __init__(self, project_dir: Path, args: argparse.Namespace):
        self.project_dir: Path = project_dir.resolve()
        self.args = args

    def process_single_file(self, path: Path) -> None:
        raise NotImplementedError("Subclasses must implement process_single_file().")

    def _initialize_file_processor(self) -> None:
        raise NotImplementedError("Subclasses must implement _initialize_file_processor().")

    def process_multi_file(self, *, reuse_handler: bool = False) -> None:
        if not reuse_handler or self.process_files_handler is None:
            self._initialize_file_processor()
        if not self.process_files_handler or not self.process_files_handler.source_dir:
            logger.info(
                f"No source directory or files for {self.__class__.__name__} at {self.project_dir}"
            )
            return

        files_to_process = list(self.process_files_handler.files)
        if getattr(self.args, "random", False):
            files_to_process = random.sample(files_to_process, len(files_to_process))
        else:
            files_to_process.sort()

        if not files_to_process:
            logger.info(f"[{self.__class__.__name__}] No files left to process.")
            return

        max_workers = max(1, int(getattr(self.args, "processes", 1)))
        priority = str(getattr(self.args, "priority", ProcessPriority.IDLE.value))
        set_subprocess_priority(priority)
        logger.info(
            f"[{self.__class__.__name__}] Processing {len(files_to_process)} file(s) "
            f"with {max_workers} worker(s) (priority={priority})."
        )

        if max_workers == 1:
            for file_path in files_to_process:
                try:
                    self.process_single_file(file_path)
                except Exception as exc:
                    logger.error(
                        f"Task error for {file_path.name}: {type(exc).__name__}: {exc}\n"
                        f"{traceback.format_exc()}"
                    )
            logger.info(f"[{self.__class__.__name__}] Batch complete.")
            return

        with multiprocessing.Manager() as manager:
            whisper_lock = manager.Lock()
            executor = concurrent.futures.ProcessPoolExecutor(
                max_workers=max_workers,
                initializer=_init_worker,
                initargs=(whisper_lock, priority),
            )
            try:
                futures = {
                    executor.submit(self.process_single_file, file_path): file_path
                    for file_path in files_to_process
                }
                for future in concurrent.futures.as_completed(futures):
                    file_path = futures[future]
                    try:
                        future.result()
                        logger.debug(f"Completed task for: {file_path.name}")
                    except Exception as exc:
                        tb_str = "".join(traceback.format_exception(exc))
                        logger.error(
                            f"Worker error for {file_path.name}: {type(exc).__name__}: {exc}\n{tb_str}"
                        )
            except KeyboardInterrupt:
                logger.warning("KeyboardInterrupt received; cancelling pending futures.")
                executor.shutdown(wait=False, cancel_futures=True)
                raise
            else:
                executor.shutdown(wait=True)

        logger.info(f"[{self.__class__.__name__}] Batch complete.")

    def _check_pre_run_status(self, encoder_instance: Encoder, filename: str) -> bool:
        """Handle terminal or max-retry states before invoking `encoder_instance.start()`."""
        job_info = encoder_instance.encode_info
        if job_info.status == JobStatus.COMPLETED:
            logger.info(f"{filename} already completed; running post_actions.")
            encoder_instance.post_actions()
            return False
        if job_info.status == JobStatus.SKIPPED:
            logger.info(f"{filename} previously skipped; running post_actions.")
            encoder_instance.post_actions()
            return False
        if job_info.status == JobStatus.ERROR_PERMANENT:
            logger.warning(f"{filename} has a permanent error; running post_actions.")
            encoder_instance.post_actions()
            return False
        if job_info.status == JobStatus.ERROR_RETRYABLE and job_info.retry_count >= MAX_ENCODE_RETRIES:
            logger.error(f"{filename} reached max retries ({MAX_ENCODE_RETRIES}); marking permanent.")
            job_info.dump(
                status=JobStatus.ERROR_PERMANENT,
                last_error_message="Max retries reached.",
            )
            encoder_instance.post_actions()
            return False
        return True

    def common_post_actions(self) -> None:
        if self.process_files_handler:
            self.process_files_handler.remove_empty_dirs()
            self.process_files_handler.delete_temp_folders()
        SuccessLog.generate_combined_log_yaml(self.project_dir)


class PhoneEncodingPipeline(BaseEncodeStarter):
    """Pipeline for mobile-optimized video and audio-only encoding profiles."""

    def __init__(self, project_dir: Path, args: argparse.Namespace):
        super().__init__(project_dir, args)
        profile_name = "iphone_audio" if args.audio_only else "iphone_video"
        self.profile = get_profile(profile_name)
        if args.audio_only:
            dir_name = self.profile.output_dir_name or AUDIO_ENCODED_ROOT_DIR_NAME
        else:
            dir_name = self.profile.output_dir_name or OUTPUT_DIR_IPHONE_NAME
        self.encoded_dir = (self.project_dir / dir_name).resolve()
        self.encoded_dir.mkdir(parents=True, exist_ok=True)

    def _initialize_file_processor(self) -> None:
        if self.args.audio_only:
            self.process_files_handler = ProcessAudioFiles(self.project_dir, self.args)
        else:
            self.process_files_handler = ProcessPhoneFiles(self.project_dir, self.args)

    def process_single_file(self, path: Path) -> None:
        encoder_instance: Encoder | None = None
        try:
            media_file = MediaFile(path, project_dir=self.project_dir)
            if self.args.audio_only:
                encoder_instance = AudioEncoder(
                    media_file,
                    target_bit_rate=self.profile.audio_bitrate_bps,
                    args=self.args,
                    project_dir=self.project_dir,
                    codec_name=self.profile.audio_codec,
                )
            else:
                encoder_instance = PhoneVideoEncoder(
                    media_file,
                    args=self.args,
                    profile=self.profile,
                    project_dir=self.project_dir,
                )

            if not self._check_pre_run_status(encoder_instance, path.name):
                return

            logger.info(
                f"Starting PhonePipeline task for {path.name} (status={encoder_instance.encode_info.status})"
            )
            encoder_instance.start()
        except (NoDurationFoundException, MediaFileException) as media_err:
            logger.warning(f"PhonePipeline skipped unreadable media file {path.name}: {media_err}")
            return
        except Exception as exc:
            logger.error(
                f"PhonePipeline unhandled error for {path.name}: {exc}\n"
                f"{''.join(traceback.format_exception(exc))}"
            )
            if encoder_instance is not None and hasattr(encoder_instance, "encode_info"):
                encoder_instance.encode_info.dump(
                    status=JobStatus.ERROR_RETRYABLE,
                    last_error_message=f"Unhandled Pipeline Error: {exc}",
                    increment_retry_count=True,
                )
                try:
                    encoder_instance.post_actions()
                except Exception as post_err:
                    logger.error(f"Error during post_actions for {path.name}: {post_err}")
            raise

    def post_actions(self) -> None:
        self.common_post_actions()
        if self.process_files_handler:
            if self.args.audio_only:
                raw_dir = (self.project_dir / AUDIO_ENCODED_RAW_DIR_NAME).resolve()
            else:
                raw_dir = (self.project_dir / COMPLETED_RAW_DIR_NAME / "phone_encoded_raw").resolve()
            self.process_files_handler.move_raw_folder_if_no_process_files(raw_dir)
        try:
            cleanup_empty_error_dirs(self.project_dir)
        except Exception as exc:
            logger.error(f"Error during empty error dir cleanup: {exc}")


class StandardVideoPipeline(BaseEncodeStarter):
    """Main AV1 pipeline combining profile-aligned `ab-av1` CRF search and FFmpeg encode."""

    def __init__(self, project_dir: Path, args: argparse.Namespace):
        super().__init__(project_dir, args)
        profile_name = getattr(args, "profile", "default")
        self.profile = get_profile(profile_name)
        self.encoded_dir = (self.project_dir / VIDEO_OUT_DIR_NAME).resolve()
        self.encoded_dir.mkdir(parents=True, exist_ok=True)

    def _initialize_file_processor(self) -> None:
        self.process_files_handler = ProcessVideoFiles(self.project_dir, self.args)

    def process_single_file(self, file_path: Path) -> None:
        media_file: MediaFile | None = None
        video_encoder: VideoEncoder | None = None

        try:
            media_file = MediaFile(file_path, project_dir=self.project_dir)
            video_encoder = VideoEncoder(
                media_file,
                args=self.args,
                profile=self.profile,
                project_dir=self.project_dir,
            )

            if not self._check_pre_run_status(video_encoder, file_path.name):
                return

            logger.info(
                f"Starting StandardPipeline task for {file_path.name} "
                f"(status={video_encoder.encode_info.status}, profile={self.profile.name})"
            )
            video_encoder.start()
        except (NoDurationFoundException, MediaFileException) as media_err:
            logger.warning(f"StandardPipeline skipped unreadable media file {file_path.name}: {media_err}")
            if media_file and media_file.md5 and media_file.md5 != "error":
                cache_dir = self.encoded_dir / media_file.relative_dir / ".encode_info_cache"
                job_info = EncodeInfo(media_file.md5, storage_dir=cache_dir)
                job_info.load()
                job_info.dump(
                    status=JobStatus.ERROR_PERMANENT,
                    last_error_message=f"MediaFile Error: {media_err}",
                )
            if (
                isinstance(media_err, NoDurationFoundException)
                and media_file
                and media_file.path.exists()
            ):
                target_dir = get_error_dirs(self.project_dir).no_duration / media_file.relative_dir
                target_dir.mkdir(parents=True, exist_ok=True)
                target_path = target_dir / media_file.filename
                if media_file.path.resolve() != target_path.resolve():
                    try:
                        shutil.move(str(media_file.path), str(target_path))
                    except OSError as move_err:
                        logger.error(f"Could not move {media_file.filename} to {target_path}: {move_err}")
            return
        except Exception as exc:
            logger.error(
                f"StandardPipeline unhandled error for {file_path.name}: {exc}\n"
                f"{''.join(traceback.format_exception(exc))}"
            )
            if video_encoder is not None and hasattr(video_encoder, "encode_info"):
                video_encoder.encode_info.dump(
                    status=JobStatus.ERROR_RETRYABLE,
                    last_error_message=f"Unhandled Pipeline Error: {exc}",
                    increment_retry_count=True,
                )
                try:
                    video_encoder.post_actions()
                except Exception as post_err:
                    logger.error(f"Error during post_actions for {file_path.name}: {post_err}")
            raise

    def _perform_file_management_actions(self, *, is_final_run: bool = False) -> None:
        if not self.process_files_handler or not self.process_files_handler.source_dir:
            return
        try:
            self.process_files_handler.remove_empty_dirs()
            self.process_files_handler.delete_temp_folders()
            if is_final_run:
                raw_root = (self.project_dir / COMPLETED_RAW_DIR_NAME).resolve()
                self.process_files_handler.move_raw_folder_if_no_process_files(raw_root)
                try:
                    cleanup_empty_error_dirs(self.project_dir)
                except Exception as exc:
                    logger.error(f"Error during empty error dir cleanup: {exc}")
            SuccessLog.generate_combined_log_yaml(self.project_dir)
        except Exception as exc:
            logger.error(
                f"File management actions failed: {exc}\n{''.join(traceback.format_exception(exc))}"
            )

    def run(self) -> None:
        logger.info(f"StandardPipeline starting at: {self.project_dir}")
        self._initialize_file_processor()
        if not self.process_files_handler or not self.process_files_handler.source_dir:
            logger.info("No source directory found; exiting.")
            return
        self._perform_file_management_actions(is_final_run=False)
        try:
            self.process_multi_file(reuse_handler=True)
        except KeyboardInterrupt:
            logger.warning("Interrupted by user; running final cleanup.")
        except Exception as exc:
            logger.error(
                f"Unexpected error during multi-file processing: {exc}\n"
                f"{''.join(traceback.format_exception(exc))}"
            )
        finally:
            self._perform_file_management_actions(is_final_run=True)
            logger.info("StandardPipeline finished.")
