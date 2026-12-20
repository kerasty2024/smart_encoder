"""Standard AV1 video encoding service aligned with `ab-av1` profile parameters."""

import shutil
from datetime import timedelta
from fractions import Fraction
from pathlib import Path
from typing import Any

import yaml
from loguru import logger

from ..config.common import COMMAND_TEXT, JobStatus, get_error_dirs
from ..config.video import (
    AUDIO_OPUS_CODECS,
    BITMAP_SUBTITLE_CODECS,
    COMPLETED_RAW_DIR_NAME,
    MP4_NATIVE_SUBTITLE_CODECS,
    OPUS_ENCODER,
    TEXT_SUBTITLE_CODECS,
    VIDEO_COMMENT_ENCODED,
    VIDEO_OUT_DIR_NAME,
    EncodingProfile,
    get_profile,
)
from ..domain.exceptions import EncodingException, MP4MKVEncodeFailException
from ..domain.media import MediaFile
from ..utils.ffmpeg_utils import build_svtav1_params, run_cmd
from ..utils.format_utils import format_timedelta, formatted_size
from ..utils.io_utils import format_cmd_for_log, format_crf, safe_int
from .encoder_base import Encoder
from .preprocessing_service import PreVideoEncoder


def _is_unrecoverable_input_error(stderr: str) -> bool:
    """Return True when FFmpeg hit EOF with zero decodable stream packets."""
    lower = stderr.lower()
    if "cannot determine format of input" in lower and "after eof" in lower:
        return True
    return "could not open encoder before eof" in lower and "received no packets" in lower


class VideoEncoder(Encoder):
    """High-quality AV1 encoder sharing exact profile parameters with `PreVideoEncoder`."""

    pre_encoder: PreVideoEncoder

    def __init__(
        self,
        media_file: MediaFile,
        args: Any,
        profile: EncodingProfile | None = None,
        project_dir: Path | None = None,
    ):
        resolved_project_dir = (project_dir or media_file.project_dir).resolve()
        super().__init__(media_file, args, project_dir=resolved_project_dir)

        profile_name = getattr(args, "profile", "default") if args else "default"
        self.profile: EncodingProfile = profile or get_profile(profile_name)

        self.encoded_dir = (
            self.project_dir / VIDEO_OUT_DIR_NAME / self.original_media_file.relative_dir
        ).resolve()
        self.encoded_file = self.encoded_dir / f"{self.original_media_file.stem}.mp4"
        self.success_log_output_dir = self.encoded_dir
        self.encoded_raw_files_target_dir = (
            self.project_dir / COMPLETED_RAW_DIR_NAME / self.original_media_file.relative_dir
        ).resolve()

        self.pre_encoder = PreVideoEncoder(
            media_file,
            manual_mode_flag=bool(getattr(args, "manual_mode", False)),
            args=args,
            profile=self.profile,
            project_dir=self.project_dir,
        )
        self.encode_info = self.pre_encoder.encode_info_handler

    def _requires_mkv_container(self) -> bool:
        """Select MKV directly when bitmap subtitles are present to avoid wasted MP4 retries."""
        return any(
            str(s.get("codec_name", "")).lower() in BITMAP_SUBTITLE_CODECS
            for s in self.pre_encoder.output_subtitle_streams
        )

    def _compute_keyint_frames(self) -> int:
        """Convert profile keyframe interval in seconds to integer frames."""
        fps = 24.0
        if self.pre_encoder.output_video_streams:
            avg_fps = str(self.pre_encoder.output_video_streams[0].get("avg_frame_rate", "0/0"))
            if "/" in avg_fps:
                try:
                    frac = Fraction(avg_fps)
                    if 1 <= frac <= 240:
                        fps = float(frac)
                except (ValueError, ZeroDivisionError):
                    pass
        return max(24, round(fps * max(1, self.profile.keyint_sec)))

    def _effective_preset(self) -> int:
        pre_data = self.encode_info.pre_encoder_data or {}
        if getattr(self.args, "preset", None) is not None:
            return int(self.args.preset)
        if pre_data.get("preset") is not None:
            return int(pre_data["preset"])
        return self.profile.preset

    def _effective_svtav1_params(self) -> str:
        lp_override = getattr(self.args, "lp", None)
        if lp_override is not None:
            return build_svtav1_params(self.profile, lp_override=int(lp_override))
        pre_data = self.encode_info.pre_encoder_data or {}
        if isinstance(pre_data.get("svtav1_params"), str) and pre_data["svtav1_params"]:
            return pre_data["svtav1_params"]
        return build_svtav1_params(self.profile)

    def _effective_pix_fmt(self) -> str:
        pre_data = self.encode_info.pre_encoder_data or {}
        return str(pre_data.get("pix_fmt") or self.profile.pix_fmt)

    def encode(self) -> None:
        self.encoder_codec_name = self.encode_info.encoder or self.profile.encoder
        self.crf = self.encode_info.crf if self.encode_info.crf else self.profile.manual_crf

        if not self.encoder_codec_name or self.crf is None or self.crf <= 0:
            msg = f"Invalid encoder/CRF from pre-encoder: encoder='{self.encoder_codec_name}', crf={self.crf}"
            self.failed_action("", msg, -1, is_retryable_error=False)
            raise EncodingException(msg)

        if not (
            self.pre_encoder.output_video_streams
            or self.pre_encoder.output_audio_streams
            or self.pre_encoder.output_subtitle_streams
        ):
            self.pre_encoder._restore_from_state()

        if not (
            self.pre_encoder.output_video_streams
            or self.pre_encoder.output_audio_streams
            or self.pre_encoder.output_subtitle_streams
        ):
            msg = "No processable streams selected or restored."
            self.failed_action("", msg, -1, is_retryable_error=False)
            raise EncodingException(msg)

        target_ext = ".mkv" if self._requires_mkv_container() else ".mp4"
        if target_ext == ".mkv":
            logger.info(
                f"Bitmap subtitle detected in {self.original_media_file.filename}; targeting .mkv directly."
            )
        self.encoded_file = self.encoded_dir / f"{self.original_media_file.stem}{target_ext}"
        self._ffmpeg_encode_video()

    def _build_encode_command(self, output_path: Path) -> list[str]:
        """Build argv list directly without string splitting or forced CFR `-r`."""
        preset = self._effective_preset()
        pix_fmt = self._effective_pix_fmt()
        svt_params = self._effective_svtav1_params()
        keyint_frames = self._compute_keyint_frames()
        fps_mode = self.profile.fps_mode or "passthrough"

        cmd: list[str] = [
            "ffmpeg",
            "-y",
            "-i",
            str(self.original_media_file.path.resolve()),
        ]

        if self.pre_encoder.output_video_streams:
            v_index = safe_int(self.pre_encoder.output_video_streams[0].get("index"), 0)
            cmd.extend(["-map", f"0:{v_index}"])

        cmd.extend(
            [
                "-c:v",
                self.encoder_codec_name,
                "-crf",
                format_crf(self.crf or self.profile.manual_crf),
                "-fps_mode",
                fps_mode,
            ]
        )
        if "svtav1" in self.encoder_codec_name.lower():
            cmd.extend(["-preset", str(preset), "-g", str(keyint_frames)])
            if pix_fmt:
                cmd.extend(["-pix_fmt", pix_fmt])
            if svt_params:
                cmd.extend(["-svtav1-params", svt_params])
        elif pix_fmt:
            cmd.extend(["-pix_fmt", pix_fmt])

        for audio_idx, audio_stream in enumerate(self.pre_encoder.output_audio_streams):
            a_index = safe_int(audio_stream.get("index"), 0)
            input_codec = str(audio_stream.get("codec_name", "")).lower()
            channels = safe_int(audio_stream.get("channels"), 2)
            cmd.extend(["-map", f"0:{a_index}"])
            if input_codec in AUDIO_OPUS_CODECS and channels <= 2:
                orig_br = safe_int(audio_stream.get("bit_rate"), 0)
                target_br = min(orig_br, 500_000) if orig_br > 0 else 250_000
                cmd.extend([f"-c:a:{audio_idx}", OPUS_ENCODER, f"-b:a:{audio_idx}", str(target_br)])
            else:
                cmd.extend([f"-c:a:{audio_idx}", "copy"])

        is_mkv_target = self.encoded_file.suffix.lower() == ".mkv"
        for sub_idx, sub_stream in enumerate(self.pre_encoder.output_subtitle_streams):
            s_index = safe_int(sub_stream.get("index"), 0)
            input_sub = str(sub_stream.get("codec_name", "")).lower()
            cmd.extend(["-map", f"0:{s_index}"])
            if is_mkv_target or input_sub in MP4_NATIVE_SUBTITLE_CODECS:
                cmd.extend([f"-c:s:{sub_idx}", "copy"])
            elif input_sub in TEXT_SUBTITLE_CODECS:
                cmd.extend([f"-c:s:{sub_idx}", "mov_text"])
            else:
                cmd.extend([f"-c:s:{sub_idx}", "mov_text"])

        cmd.extend(["-metadata", f"comment={self.encoded_comment_text}", str(output_path.resolve())])
        self.encode_cmd_list = cmd
        return cmd

    def _set_metadata_comment(self, update_dic: dict[str, Any] | None = None) -> None:
        comment_data: dict[str, Any] = {
            "comment_tag": VIDEO_COMMENT_ENCODED,
            "profile": self.profile.name,
            "encoder_options": {
                "codec": self.encoder_codec_name or "N/A",
                "crf": self.crf if self.crf is not None else "N/A",
                "preset": self._effective_preset(),
                "pix_fmt": self._effective_pix_fmt(),
                "target_vmaf": self.profile.target_vmaf,
                "pre_encode_manual_mode": self.pre_encoder.is_manual_mode,
            },
            "source_file_info": {
                "name": self.original_media_file.path.name,
                "size_bytes": self.original_media_file.size,
                "size_formatted": formatted_size(self.original_media_file.size),
                "md5": self.original_media_file.md5,
                "sha256": self.original_media_file.sha256,
            },
        }
        if update_dic:
            comment_data["process_notes"] = dict(update_dic)
        self.encoded_comment_text = yaml.safe_dump(
            comment_data,
            default_flow_style=True,
            sort_keys=False,
            allow_unicode=True,
            width=99999,
        ).strip()

    def _run_encode_attempt(
        self,
        staging_path: Path,
        update_log_comment_dict: dict[str, Any] | None = None,
    ):
        self._set_metadata_comment(update_log_comment_dict)
        cmd_list = self._build_encode_command(staging_path)
        cmd_str = format_cmd_for_log(cmd_list)
        self.encode_info.dump(
            status=JobStatus.ENCODING_FFMPEG_STARTED,
            ffmpeg_command=cmd_str,
            temp_output_path=str(self.encoded_file),
            encoder=self.encoder_codec_name,
            crf=self.crf,
        )
        return run_cmd(
            cmd_list,
            src_file_for_log=self.original_media_file.path,
            error_log_dir_for_run_cmd=self.error_dir_base,
            show_cmd=__debug__,
            cmd_log_file_path=self.encoded_dir / COMMAND_TEXT,
        )

    def _ffmpeg_encode_video(
        self,
        update_log_comment_dict: dict[str, Any] | None = None,
        is_oversized_retry: bool = False,
    ) -> None:
        staging_path = self._staging_path_for(self.encoded_file)
        staging_path.unlink(missing_ok=True)
        res = self._run_encode_attempt(staging_path, update_log_comment_dict)

        if res and res.returncode == 0 and staging_path.is_file():
            if not is_oversized_retry:
                self._check_and_handle_oversized(staging_path)
            else:
                ok, reason = self._finalize_encoded_output(
                    staging_path, self.encoded_file, require_video=True
                )
                if not ok:
                    self.failed_action(res.stdout, reason, -1, is_retryable_error=True)
                    raise EncodingException(reason)
            return

        if (
            self.encoded_file.suffix.lower() == ".mp4"
            and not is_oversized_retry
            and not (res and _is_unrecoverable_input_error(res.stderr or ""))
        ):
            logger.warning(
                f"MP4 encode failed for {self.original_media_file.filename} (rc={res.returncode if res else 'N/A'}); retrying with .mkv."
            )
            staging_path.unlink(missing_ok=True)
            self.encoded_file = self.encoded_file.with_suffix(".mkv")
            mkv_staging = self._staging_path_for(self.encoded_file)
            mkv_staging.unlink(missing_ok=True)
            res_mkv = self._run_encode_attempt(mkv_staging, update_log_comment_dict)

            if res_mkv and res_mkv.returncode == 0 and mkv_staging.is_file():
                self._check_and_handle_oversized(mkv_staging)
                return

            mkv_staging.unlink(missing_ok=True)
            err_stderr = res_mkv.stderr if res_mkv else (res.stderr if res else "")
            self.failed_action(
                res_mkv.stdout if res_mkv else (res.stdout if res else ""),
                err_stderr,
                res_mkv.returncode if res_mkv else (res.returncode if res else -1),
                is_retryable_error=not _is_unrecoverable_input_error(err_stderr),
            )
            raise MP4MKVEncodeFailException(
                f"Both MP4 and MKV encoding attempts failed for {self.original_media_file.filename}"
            )

        staging_path.unlink(missing_ok=True)
        err_stderr = res.stderr if res else ""
        self.failed_action(
            res.stdout if res else "",
            err_stderr,
            res.returncode if res else -1,
            is_retryable_error=not _is_unrecoverable_input_error(err_stderr),
        )
        raise EncodingException(f"ffmpeg encode failed for {self.encoded_file.name}")

    def _check_and_handle_oversized(self, staging_path: Path, attempt: int = 1) -> bool:
        """Retry with higher CRF while staging output exceeds source size, then finalize atomically."""
        if not staging_path.is_file():
            self.no_error = False
            self.encode_info.dump(
                status=JobStatus.ERROR_PERMANENT,
                last_error_message="Staging output missing for oversized check.",
            )
            return False

        current_size = staging_path.stat().st_size
        if current_size <= self.original_media_file.size:
            ok, reason = self._finalize_encoded_output(
                staging_path, self.encoded_file, require_video=True
            )
            if not ok:
                self.failed_action("", reason, -1, is_retryable_error=True)
                raise EncodingException(reason)
            self.no_error = True
            return True

        logger.warning(
            f"Attempt {attempt}: oversized output ({formatted_size(current_size)} > "
            f"{formatted_size(self.original_media_file.size)}) at CRF {format_crf(self.crf or self.profile.manual_crf)}."
        )
        staging_path.unlink(missing_ok=True)

        current_crf = float(self.crf if self.crf is not None else self.profile.manual_crf)
        max_crf = float(self.profile.max_crf)
        if current_crf >= max_crf:
            error_msg = f"Max CRF ({format_crf(max_crf)}) still exceeded original file size."
            self.no_error = False
            self.move_to_oversized_error_dir()
            self.encode_info.dump(
                status=JobStatus.ERROR_PERMANENT,
                last_error_message=error_msg,
                crf=current_crf,
            )
            return False

        oversize_ratio = current_size / max(1, self.original_media_file.size)
        increment = max(3.0, float(round(3 + (oversize_ratio - 1) * 10)))
        self.crf = min(max_crf, current_crf + increment)
        self.encode_info.dump(
            crf=self.crf,
            last_error_message=f"Oversized; retrying at CRF {format_crf(self.crf)} (attempt {attempt + 1})",
        )

        self._ffmpeg_encode_video(
            update_log_comment_dict={
                "oversized_retry_attempt": attempt + 1,
                "new_crf_for_oversized": self.crf,
            },
            is_oversized_retry=True,
        )
        if self.no_error:
            return self._check_and_handle_oversized(
                self._staging_path_for(self.encoded_file),
                attempt=attempt + 1,
            )
        return False

    def move_to_oversized_error_dir(self) -> None:
        oversized_dir = (
            get_error_dirs(self.project_dir).oversized / self.original_media_file.relative_dir
        )
        oversized_dir.mkdir(parents=True, exist_ok=True)
        target_path = oversized_dir / self.original_media_file.filename
        if self.original_media_file.path.exists() and self.original_media_file.path.resolve() != target_path.resolve():
            try:
                shutil.move(str(self.original_media_file.path), str(target_path))
                self.current_error_output_path = target_path
            except OSError as exc:
                logger.error(f"Could not move oversized original file {target_path}: {exc}")

    def write_success_log(
        self,
        log_date_in_filename: bool = True,
        update_dic: dict[str, Any] | None = None,
    ) -> None:
        pre_data = self.encode_info.pre_encoder_data or {}
        crf_seconds = pre_data.get("crf_checking_time_seconds")
        best_ratio = pre_data.get("best_ratio")
        video_meta: dict[str, Any] = {
            "pre_encode_info": {
                "profile": pre_data.get("profile_name", self.profile.name),
                "is_manual_mode": pre_data.get("is_manual_mode", "N/A"),
                "preset": self._effective_preset(),
                "pix_fmt": self._effective_pix_fmt(),
                "estimated_size_ratio_percent": (
                    round(float(best_ratio) * 100, 2) if best_ratio is not None else None
                ),
                "crf_checking_time_formatted": format_timedelta(
                    timedelta(seconds=float(crf_seconds) if crf_seconds is not None else 0.0)
                ),
                "metric_name": pre_data.get("metric_name", "vmaf"),
                "metric_score": pre_data.get("metric_score"),
                "target_vmaf_for_pre_encode": self.profile.target_vmaf,
            }
        }
        if update_dic:
            video_meta.update(update_dic)
        super().write_success_log(log_date_in_filename=log_date_in_filename, update_dic=video_meta)
