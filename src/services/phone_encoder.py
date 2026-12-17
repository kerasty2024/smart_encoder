"""Mobile-optimized video encoder service using the `iphone_video` profile."""

from pathlib import Path
from typing import Any

import yaml
from loguru import logger

from ..config.common import COMMAND_TEXT, JobStatus
from ..config.video import (
    COMPLETED_RAW_DIR_NAME,
    OUTPUT_DIR_IPHONE_NAME,
    VIDEO_COMMENT_ENCODED,
    EncodingProfile,
    get_profile,
)
from ..domain.exceptions import EncodingException
from ..domain.media import MediaFile
from ..domain.temp_models import EncodeInfo
from ..utils.ffmpeg_utils import run_cmd
from ..utils.format_utils import formatted_size
from ..utils.io_utils import format_cmd_for_log
from .encoder_base import Encoder


class PhoneVideoEncoder(Encoder):
    """Encode video with fixed mobile bitrate, scaling, and FPS settings."""

    def __init__(
        self,
        media_file: MediaFile,
        args: Any,
        profile: EncodingProfile | None = None,
        project_dir: Path | None = None,
    ):
        resolved_project_dir = (project_dir or media_file.project_dir).resolve()
        super().__init__(media_file, args, project_dir=resolved_project_dir)

        self.profile: EncodingProfile = profile or get_profile("iphone_video")
        out_dir_name = self.profile.output_dir_name or OUTPUT_DIR_IPHONE_NAME
        self.encoded_dir = (self.project_dir / out_dir_name).resolve()
        self.encoder_codec_name = self.profile.encoder
        self.audio_encoder_codec_name = self.profile.audio_codec
        self.success_log_output_dir = self.project_dir
        self.encoded_file = self.encoded_dir / f"{self.original_media_file.stem}.mp4"
        self.encoded_raw_files_target_dir = (
            self.project_dir
            / COMPLETED_RAW_DIR_NAME
            / "phone_encoded_raw"
            / self.original_media_file.relative_dir
        ).resolve()

        cache_dir = self.encoded_dir / ".encode_info_cache"
        self.encode_info = EncodeInfo(media_file.md5, storage_dir=cache_dir)
        if not self.encode_info.load():
            self.encode_info.dump(
                status=JobStatus.PENDING,
                ori_video_path=str(media_file.path),
            )

    def _set_metadata_comment(self) -> None:
        comment_data = {
            "comment_tag": VIDEO_COMMENT_ENCODED,
            "encoding_profile": self.profile.name,
            "target_codec_video": self.encoder_codec_name,
            "target_video_bitrate_bps": self.profile.video_bitrate_bps,
            "target_codec_audio": self.audio_encoder_codec_name,
            "target_audio_bitrate_bps": self.profile.audio_bitrate_bps,
            "source_file_info": {
                "name": self.original_media_file.filename,
                "size_formatted": formatted_size(self.original_media_file.size),
                "md5": self.original_media_file.md5,
            },
        }
        self.encoded_comment_text = yaml.safe_dump(
            comment_data,
            default_flow_style=True,
            sort_keys=False,
            allow_unicode=True,
            width=99999,
        ).strip()

    def _build_command(self, output_path: Path) -> list[str]:
        cmd = ["ffmpeg", "-y", "-i", str(self.original_media_file.path.resolve())]
        if self.profile.video_filter:
            cmd.extend(["-vf", self.profile.video_filter])
        if self.profile.fps is not None:
            cmd.extend(["-r", str(self.profile.fps)])
        cmd.extend(
            [
                "-c:v",
                self.encoder_codec_name,
                "-preset",
                str(self.profile.preset),
                "-pix_fmt",
                self.profile.pix_fmt,
                # Pass bps directly (previous code appended "k", yielding 30 Mbps instead of 30 kbps).
                "-b:v",
                str(self.profile.video_bitrate_bps),
                "-c:a",
                self.audio_encoder_codec_name,
                "-b:a",
                str(self.profile.audio_bitrate_bps),
                "-metadata",
                f"comment={self.encoded_comment_text}",
                str(output_path.resolve()),
            ]
        )
        return cmd

    def encode(self) -> None:
        self._set_metadata_comment()
        self.encoded_dir.mkdir(parents=True, exist_ok=True)
        staging_path = self._staging_path_for(self.encoded_file)
        staging_path.unlink(missing_ok=True)

        self.encode_cmd_list = self._build_command(staging_path)
        logger.debug(f"PhoneVideoEncoder cmd: {format_cmd_for_log(self.encode_cmd_list)}")

        self.encode_info.dump(
            status=JobStatus.ENCODING_FFMPEG_STARTED,
            ffmpeg_command=format_cmd_for_log(self.encode_cmd_list),
            temp_output_path=str(self.encoded_file),
            encoder=self.encoder_codec_name,
        )

        res = run_cmd(
            self.encode_cmd_list,
            src_file_for_log=self.original_media_file.path,
            error_log_dir_for_run_cmd=self.error_dir_base,
            show_cmd=__debug__,
            cmd_log_file_path=self.encoded_dir / COMMAND_TEXT,
        )

        if res and res.returncode == 0 and staging_path.is_file():
            ok, reason = self._finalize_encoded_output(
                staging_path, self.encoded_file, require_video=True
            )
            if ok:
                self.no_error = True
                return
            self.failed_action(res.stdout, reason, -1, is_retryable_error=True)
            raise EncodingException(reason)

        staging_path.unlink(missing_ok=True)
        self.failed_action(
            res.stdout if res else "",
            res.stderr if res else "",
            res.returncode if res else -1,
            is_retryable_error=True,
        )
        raise EncodingException(f"PhoneVideoEncoding failed for {self.original_media_file.filename}")
