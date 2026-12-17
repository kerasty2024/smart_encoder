"""Pre-encoding media analysis, skip evaluation, stream selection, and CRF search."""

import shutil
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from loguru import logger

from ..config.common import (
    LANGUAGE_WORDS,
    MAX_ENCODE_RETRIES,
    JobStatus,
    get_error_dirs,
)
from ..config.video import (
    AV1_ENCODER,
    SKIP_VIDEO_CODEC_NAMES,
    VIDEO_BITRATE_LOW_THRESHOLD,
    VIDEO_COMMENT_ENCODED,
    VIDEO_OUT_DIR_NAME,
    EncodingProfile,
    get_profile,
)
from ..config.video import (
    EXCEPT_FORMAT as EXCEPT_VIDEO_FORMATS,
)
from ..domain.exceptions import (
    BitRateTooLowException,
    CRFSearchFailedException,
    FileAlreadyEncodedException,
    FormatExcludedException,
    NoAudioStreamException,
    NoStreamsFoundException,
    PreprocessingException,
    SkippedFileException,
)
from ..domain.media import MediaFile
from ..domain.temp_models import EncodeInfo
from ..utils.ffmpeg_utils import (
    build_ab_av1_crf_search_cmd,
    build_svtav1_params,
    detect_audio_language_multi_segments,
    parse_ab_av1_output,
    run_cmd,
)
from ..utils.format_utils import format_timedelta
from ..utils.io_utils import append_text_locked, format_cmd_for_log, safe_int


class PreEncoder:
    """Base preprocessing state machine for evaluating skips and encoding parameters."""

    def __init__(
        self,
        media_file: MediaFile,
        manual_mode_flag: bool = False,
        args: Any | None = None,
        comment_tag_encoded: str = "",
        relevant_bitrate_for_check: int = 0,
        relevant_stream_count_for_check: int = 0,
        low_bitrate_threshold_config: int = VIDEO_BITRATE_LOW_THRESHOLD,
        output_base_dir_config: Path | None = None,
        project_dir: Path | None = None,
    ):
        self.media_file = media_file
        self.is_manual_mode = manual_mode_flag
        self.args = args
        self.project_dir = (project_dir or media_file.project_dir).resolve()
        self.error_dir_base = get_error_dirs(self.project_dir).base
        self.start_time = datetime.now().astimezone()

        self.comment_tag_for_encoded_check = comment_tag_encoded
        self.bit_rate_relevant = relevant_bitrate_for_check
        self.encode_stream_count_relevant = relevant_stream_count_for_check
        self.bit_rate_low_threshold = low_bitrate_threshold_config

        self.output_base_dir = (
            output_base_dir_config.resolve()
            if output_base_dir_config is not None
            else (self.project_dir / VIDEO_OUT_DIR_NAME).resolve()
        )
        self.file_specific_output_dir = self.output_base_dir / self.media_file.relative_dir
        self.file_specific_output_dir.mkdir(parents=True, exist_ok=True)
        self.skip_log_path = self.file_specific_output_dir / "pre_encode_skipped.txt"
        self.renamed_file_on_skip_or_error: Path | None = None

        self.best_encoder: str = ""
        self.best_crf: float = 0.0
        self.output_video_streams: list[dict[str, Any]] = []
        self.output_audio_streams: list[dict[str, Any]] = []
        self.output_subtitle_streams: list[dict[str, Any]] = []
        self.crf_checking_time: timedelta | None = None
        self.best_ratio: float | None = None
        self.search_metric_name: str = "vmaf"
        self.search_metric_score: float | None = None

        encode_info_storage_dir = self.file_specific_output_dir / ".encode_info_cache"
        self.encode_info_handler = EncodeInfo(
            self.media_file.md5,
            storage_dir=encode_info_storage_dir,
        )
        if not self.encode_info_handler.load():
            self.encode_info_handler.dump(
                status=JobStatus.PENDING,
                ori_video_path=str(self.media_file.path),
                pre_encoder_data={"is_manual_mode": self.is_manual_mode},
            )
        else:
            self._restore_from_state()

    def _restore_from_state(self) -> None:
        pre_data = self.encode_info_handler.pre_encoder_data
        if not isinstance(pre_data, dict):
            return
        if pre_data.get("is_manual_mode") is not None:
            self.is_manual_mode = bool(pre_data["is_manual_mode"])
        if self.encode_info_handler.status in {
            JobStatus.CRF_SEARCH_STARTED,
            JobStatus.PREPROCESSING_DONE,
            JobStatus.ENCODING_FFMPEG_STARTED,
        }:
            self.output_video_streams = list(pre_data.get("output_video_streams") or [])
            self.output_audio_streams = list(pre_data.get("output_audio_streams") or [])
            self.output_subtitle_streams = list(pre_data.get("output_subtitle_streams") or [])
            self.best_encoder = self.encode_info_handler.encoder or str(pre_data.get("best_encoder", ""))
            self.best_crf = (
                self.encode_info_handler.crf
                if self.encode_info_handler.crf
                else float(pre_data.get("best_crf", 0.0))
            )
            self.best_ratio = pre_data.get("best_ratio")
            self.search_metric_name = str(pre_data.get("metric_name", "vmaf"))
            self.search_metric_score = pre_data.get("metric_score")
            time_sec = pre_data.get("crf_checking_time_seconds")
            if time_sec is not None:
                self.crf_checking_time = timedelta(seconds=float(time_sec))

    def start(self) -> None:
        if self.encode_info_handler.status == JobStatus.PREPROCESSING_DONE:
            self._restore_from_state()
            logger.info(f"Preprocessing already done for {self.media_file.filename}; reusing saved state.")
            return

        try:
            if self.encode_info_handler.status != JobStatus.CRF_SEARCH_STARTED:
                current_pre = dict(self.encode_info_handler.pre_encoder_data or {})
                current_pre["is_manual_mode"] = self.is_manual_mode
                self.encode_info_handler.dump(
                    status=JobStatus.PREPROCESSING_STARTED,
                    pre_encoder_data=current_pre,
                )

            self._check_if_file_should_be_skipped()
            self._determine_optimal_encoding_options()

            pre_results = self._build_pre_encoder_results()
            self.encode_info_handler.dump(
                status=JobStatus.PREPROCESSING_DONE,
                encoder=self.best_encoder,
                crf=self.best_crf,
                pre_encoder_data=pre_results,
            )
        except SkippedFileException as exc:
            self.encode_info_handler.dump(
                status=JobStatus.SKIPPED,
                last_error_message=str(exc),
            )
            raise
        except PreprocessingException as exc:
            logger.error(f"Preprocessing error for {self.media_file.filename}: {exc}")
            is_permanent = isinstance(exc, NoAudioStreamException) and not getattr(
                self.args, "allow_no_audio", False
            )
            next_status = JobStatus.ERROR_PERMANENT if is_permanent else JobStatus.ERROR_RETRYABLE
            self.encode_info_handler.dump(
                status=next_status,
                last_error_message=str(exc),
                increment_retry_count=not is_permanent,
            )
            if not self.renamed_file_on_skip_or_error and (
                next_status == JobStatus.ERROR_PERMANENT
                or self.encode_info_handler.retry_count >= MAX_ENCODE_RETRIES
            ):
                err_name = type(exc).__name__
                if not is_permanent:
                    err_name = f"max_retries_{err_name}"
                    self.encode_info_handler.dump(
                        status=JobStatus.ERROR_PERMANENT,
                        last_error_message=f"Max retries: {exc}",
                    )
                self.move_file_to_error_dir(error_subdir_name=f"preproc_err_{err_name}")
            raise
        except Exception as exc:
            logger.error(
                f"Unexpected error in PreEncoder for {self.media_file.filename}: {exc}",
                exc_info=True,
            )
            self.encode_info_handler.dump(
                status=JobStatus.ERROR_RETRYABLE,
                last_error_message=f"Unexpected PreEncoder: {exc}",
                increment_retry_count=True,
            )
            if (
                not self.renamed_file_on_skip_or_error
                and self.encode_info_handler.retry_count >= MAX_ENCODE_RETRIES
            ):
                self.encode_info_handler.dump(
                    status=JobStatus.ERROR_PERMANENT,
                    last_error_message=f"Max retries, Unexpected PreEncoder: {exc}",
                )
                self.move_file_to_error_dir(error_subdir_name="preproc_unexpected_err_max_retries")
            raise PreprocessingException(f"Unexpected pre-encoder failure: {exc}") from exc

    def _build_pre_encoder_results(self) -> dict[str, Any]:
        return {
            "best_encoder": self.best_encoder,
            "best_crf": self.best_crf,
            "output_video_streams": self.output_video_streams,
            "output_audio_streams": self.output_audio_streams,
            "output_subtitle_streams": self.output_subtitle_streams,
            "crf_checking_time_seconds": (
                self.crf_checking_time.total_seconds() if self.crf_checking_time is not None else None
            ),
            "best_ratio": self.best_ratio,
            "is_manual_mode": self.is_manual_mode,
            "metric_name": self.search_metric_name,
            "metric_score": self.search_metric_score,
        }

    def _check_if_file_should_be_skipped(self) -> None:
        skip_reason: str | None = None
        exc_type: type[SkippedFileException] | None = None

        if self.comment_tag_for_encoded_check and self.comment_tag_for_encoded_check in self.media_file.comment:
            skip_reason = f"Already encoded (comment tag '{self.comment_tag_for_encoded_check}' found)"
            exc_type = FileAlreadyEncodedException
        elif self.bit_rate_relevant <= self.bit_rate_low_threshold:
            skip_reason = (
                f"Bitrate ({self.bit_rate_relevant}bps) <= threshold ({self.bit_rate_low_threshold}bps)"
            )
            exc_type = BitRateTooLowException
        elif self.media_file.vcodec in EXCEPT_VIDEO_FORMATS:
            skip_reason = f"Format '{self.media_file.vcodec}' is in excluded list"
            exc_type = FormatExcludedException
        elif self.encode_stream_count_relevant == 0:
            skip_reason = "No relevant streams to process"
            exc_type = NoStreamsFoundException

        if skip_reason and exc_type is not None:
            logger.info(f"Skipping {self.media_file.filename}: {skip_reason}")
            append_text_locked(
                self.skip_log_path,
                f"{datetime.now().astimezone().isoformat()}: {self.media_file.path} - {skip_reason}\n",
            )
            skipped_dir = self.file_specific_output_dir / "skipped_by_pre_encoder"
            skipped_dir.mkdir(parents=True, exist_ok=True)
            target_skip_path = skipped_dir / self.media_file.filename
            if self.media_file.path.exists() and self.media_file.path.resolve() != target_skip_path.resolve():
                try:
                    shutil.move(str(self.media_file.path), str(target_skip_path))
                    self.renamed_file_on_skip_or_error = target_skip_path
                except OSError as move_err:
                    logger.error(f"Could not move skipped file {self.media_file.filename}: {move_err}")
            raise exc_type(skip_reason)

    def _determine_optimal_encoding_options(self) -> None:
        raise NotImplementedError("Subclasses must implement _determine_optimal_encoding_options().")

    def move_file_to_error_dir(self, error_subdir_name: str) -> None:
        if self.renamed_file_on_skip_or_error and self.renamed_file_on_skip_or_error.exists():
            return
        target_dir = self.error_dir_base / error_subdir_name / self.media_file.relative_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        target_path = target_dir / self.media_file.filename
        if self.media_file.path.exists() and self.media_file.path.resolve() != target_path.resolve():
            try:
                shutil.move(str(self.media_file.path), str(target_path))
                self.renamed_file_on_skip_or_error = target_path
                logger.info(f"Moved problematic file to error directory: {target_path}")
            except OSError as exc:
                logger.error(f"Failed moving file to error directory {target_path}: {exc}")


class PreVideoEncoder(PreEncoder):
    """Select streams and determine optimal CRF with `ab-av1` using a unified profile."""

    def __init__(
        self,
        media_file: MediaFile,
        manual_mode_flag: bool = False,
        args: Any | None = None,
        profile: EncodingProfile | None = None,
        project_dir: Path | None = None,
    ):
        resolved_project_dir = (project_dir or media_file.project_dir).resolve()
        profile_name = getattr(args, "profile", "default") if args else "default"
        self.profile: EncodingProfile = profile or get_profile(profile_name)
        super().__init__(
            media_file=media_file,
            manual_mode_flag=manual_mode_flag,
            args=args,
            comment_tag_encoded=VIDEO_COMMENT_ENCODED,
            relevant_bitrate_for_check=media_file.vbitrate,
            relevant_stream_count_for_check=media_file.video_stream_count,
            low_bitrate_threshold_config=VIDEO_BITRATE_LOW_THRESHOLD,
            output_base_dir_config=resolved_project_dir / VIDEO_OUT_DIR_NAME,
            project_dir=resolved_project_dir,
        )
        self.available_encoders_cfg: tuple[str, ...] = (self.profile.encoder or AV1_ENCODER,)

    def _effective_preset(self) -> int:
        override = getattr(self.args, "preset", None)
        return int(override) if override is not None else self.profile.preset

    def _effective_lp(self) -> int | None:
        override = getattr(self.args, "lp", None)
        return int(override) if override is not None else (self.profile.lp or None)

    def _build_pre_encoder_results(self) -> dict[str, Any]:
        results = super()._build_pre_encoder_results()
        results.update(
            {
                "profile_name": self.profile.name,
                "preset": self._effective_preset(),
                "pix_fmt": self.profile.pix_fmt,
                "svtav1_params": build_svtav1_params(self.profile, lp_override=self._effective_lp()),
                "keyint_sec": self.profile.keyint_sec,
                "fps_mode": self.profile.fps_mode,
            }
        )
        return results

    def _determine_optimal_encoding_options(self) -> None:
        if not (
            self.output_video_streams
            or self.output_audio_streams
            or self.output_subtitle_streams
        ):
            self._select_output_video_streams()
            try:
                self._select_output_audio_streams()
            except NoAudioStreamException:
                if getattr(self.args, "allow_no_audio", False):
                    logger.warning("No suitable audio stream found; continuing due to --allow-no-audio.")
                    self.output_audio_streams = []
                else:
                    raise
            self._select_output_subtitle_streams()
            current_pre = dict(self.encode_info_handler.pre_encoder_data or {})
            current_pre.update(
                {
                    "output_video_streams": self.output_video_streams,
                    "output_audio_streams": self.output_audio_streams,
                    "output_subtitle_streams": self.output_subtitle_streams,
                    "is_manual_mode": self.is_manual_mode,
                }
            )
            self.encode_info_handler.dump(pre_encoder_data=current_pre)

        if self.is_manual_mode:
            self.best_crf = self.profile.manual_crf
            self.best_encoder = self.available_encoders_cfg[0]
            self.crf_checking_time = timedelta(0)
            self.best_ratio = None
            logger.info(
                f"Manual mode ({self.profile.name}): encoder={self.best_encoder}, crf={self.best_crf}, preset={self._effective_preset()}."
            )
            return

        if self.encode_info_handler.status != JobStatus.CRF_SEARCH_STARTED:
            self.encode_info_handler.dump(
                status=JobStatus.CRF_SEARCH_STARTED,
                encoder="",
                crf=0.0,
                pre_encoder_data=self.encode_info_handler.pre_encoder_data,
            )

        start_time = datetime.now().astimezone()
        best_ratio: float | None = self.best_ratio
        all_failed = True

        for encoder_candidate in self.available_encoders_cfg:
            try:
                self.encode_info_handler.dump(encoder=encoder_candidate, crf=0.0)
                ab_result = self._perform_crf_search_for_encoder(encoder_candidate)
                all_failed = False
                ratio = ab_result.percent / 100.0
                if best_ratio is None or ratio < best_ratio:
                    best_ratio = ratio
                    self.best_encoder = encoder_candidate
                    self.best_crf = ab_result.crf
                    self.best_ratio = best_ratio
                    self.search_metric_name = ab_result.metric_name
                    self.search_metric_score = ab_result.metric_score
                    self.encode_info_handler.dump(encoder=self.best_encoder, crf=self.best_crf)
            except Exception as exc:
                logger.warning(f"CRF search failed for {encoder_candidate}: {exc}")

        self.crf_checking_time = datetime.now().astimezone() - start_time

        if all_failed or not self.best_encoder or self.best_crf <= 0:
            logger.warning("CRF search failed; falling back to profile manual CRF settings.")
            self.is_manual_mode = True
            self.best_crf = self.profile.manual_crf
            self.best_encoder = self.available_encoders_cfg[0]
            self.best_ratio = None
            self.crf_checking_time = timedelta(0)
        else:
            logger.info(
                f"Optimal params ({self.profile.name}): encoder={self.best_encoder}, "
                f"crf={self.best_crf}, ratio={self.best_ratio:.2%}, "
                f"{self.search_metric_name}={self.search_metric_score}, "
                f"time={format_timedelta(self.crf_checking_time)}"
            )

    def _perform_crf_search_for_encoder(self, encoder_to_test: str):
        if self.renamed_file_on_skip_or_error and self.renamed_file_on_skip_or_error.exists():
            raise SkippedFileException("File no longer at original path for CRF search.")

        temp_dir = getattr(self.args, "temp_work_dir", None)
        effective_profile = self.profile
        if encoder_to_test != self.profile.encoder:
            effective_profile = replace(self.profile, encoder=encoder_to_test)

        use_xpsnr = bool(getattr(self.args, "xpsnr", False))
        vmaf_override = getattr(self.args, "vmaf", None)
        cmd_list = build_ab_av1_crf_search_cmd(
            input_path=self.media_file.path,
            profile=effective_profile,
            preset_override=self._effective_preset(),
            lp_override=self._effective_lp(),
            vmaf_override=int(vmaf_override) if vmaf_override is not None else None,
            use_xpsnr=use_xpsnr,
            temp_dir=Path(temp_dir) if temp_dir else None,
        )
        logger.debug(f"Running ab-av1 crf-search: {format_cmd_for_log(cmd_list)}")
        res = run_cmd(cmd_list, src_file_for_log=self.media_file.path, show_cmd=__debug__)

        if res is None or res.returncode != 0:
            raise CRFSearchFailedException(
                f"ab-av1 crf-search failed for {encoder_to_test} (rc={res.returncode if res else 'N/A'})"
            )

        return parse_ab_av1_output(
            res.stdout,
            max_encoded_percent=self.profile.max_encoded_percent,
            metric_name="xpsnr" if use_xpsnr else "vmaf",
        )

    def _select_output_video_streams(self) -> None:
        if not self.media_file.video_streams:
            self.output_video_streams = []
            return

        valid_streams: list[dict[str, Any]] = []
        for stream in self.media_file.video_streams:
            codec = str(stream.get("codec_name", "")).lower()
            valid_fps = False
            fps_str = str(stream.get("avg_frame_rate", "0/0"))
            if "/" in fps_str:
                try:
                    num_s, den_s = fps_str.split("/", maxsplit=1)
                    num, den = int(num_s), int(den_s)
                    valid_fps = den != 0 and 1 <= (num / den) < 121
                except (ValueError, ZeroDivisionError):
                    valid_fps = False
            if valid_fps and codec not in SKIP_VIDEO_CODEC_NAMES:
                valid_streams.append(stream)

        if valid_streams:
            self.output_video_streams = [valid_streams[0]]
        else:
            logger.warning("No video stream with typical FPS found; falling back to first video stream.")
            self.output_video_streams = [self.media_file.video_streams[0]]

    def _select_output_audio_streams(self) -> None:
        allow_no_audio = bool(getattr(self.args, "allow_no_audio", False))
        if not self.media_file.audio_streams:
            if allow_no_audio:
                self.output_audio_streams = []
                return
            raise NoAudioStreamException(f"No audio streams found in {self.media_file.filename}.")

        if len(self.media_file.audio_streams) == 1:
            stream = self.media_file.audio_streams[0]
            if safe_int(stream.get("sample_rate"), 0) >= 8000:
                self.output_audio_streams = [stream]
                return
            if allow_no_audio:
                self.output_audio_streams = []
                return
            raise NoAudioStreamException("Single audio stream has invalid sample rate.")

        suitable = [s for s in self.media_file.audio_streams if self._is_audio_stream_language_suitable(s)]
        if not suitable:
            if allow_no_audio:
                self.output_audio_streams = []
                return
            raise NoAudioStreamException(
                f"No audio streams match desired languages for {self.media_file.filename}."
            )
        self.output_audio_streams = suitable

    def _is_audio_stream_language_suitable(self, stream_data: dict[str, Any]) -> bool:
        tags = stream_data.get("tags") or {}
        lang_tag = str(tags.get("language", "und")).lower().strip()
        if lang_tag in LANGUAGE_WORDS:
            return True
        if lang_tag not in ("", "und"):
            return False

        # Reachable now that "und" is excluded from LANGUAGE_WORDS.
        try:
            temp_dir = Path(self.args.temp_work_dir) if getattr(self.args, "temp_work_dir", None) else None
            detected = detect_audio_language_multi_segments(
                self.media_file.path,
                stream_data,
                total_media_duration_seconds=int(self.media_file.duration),
                temp_work_dir_override=temp_dir,
            ).lower()
            return detected in LANGUAGE_WORDS
        except Exception as exc:
            logger.error(f"Language detection failed for stream {stream_data.get('index')}: {exc}")
            return False

    def _select_output_subtitle_streams(self) -> None:
        if not self.media_file.subtitle_streams:
            self.output_subtitle_streams = []
            return
        self.output_subtitle_streams = [
            s
            for s in self.media_file.subtitle_streams
            if (lang := str((s.get("tags") or {}).get("language", "")).lower().strip()) in LANGUAGE_WORDS
            or lang == "und"
        ]
