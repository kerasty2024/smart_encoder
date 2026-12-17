"""Audio-only encoder service converting audio sources to Opus with verification."""

from pathlib import Path
from typing import Any

import yaml
from loguru import logger

from ..config.audio import (
    AUDIO_COMMENT_ENCODED,
    AUDIO_ENCODED_RAW_DIR_NAME,
    AUDIO_ENCODED_ROOT_DIR_NAME,
    DEFAULT_AUDIO_ENCODER,
    TARGET_BIT_RATE_IPHONE_XR,
)
from ..config.common import COMMAND_TEXT, JobStatus
from ..domain.exceptions import EncodingException
from ..domain.media import MediaFile
from ..domain.temp_models import EncodeInfo
from ..utils.ffmpeg_utils import run_cmd
from ..utils.format_utils import formatted_size
from ..utils.io_utils import format_cmd_for_log
from .encoder_base import Encoder


class AudioEncoder(Encoder):
    """Encode an audio file to Opus (or MP3) with atomic finalization."""

    def __init__(
        self,
        media_file: MediaFile,
        target_bit_rate: int = TARGET_BIT_RATE_IPHONE_XR,
        args: Any | None = None,
        project_dir: Path | None = None,
        codec_name: str = DEFAULT_AUDIO_ENCODER,
    ):
        resolved_project_dir = (project_dir or media_file.project_dir).resolve()
        super().__init__(media_file=media_file, args=args, project_dir=resolved_project_dir)

        self.encoder_codec_name = codec_name
        self.target_bit_rate = target_bit_rate
        self.encoded_dir = (
            self.project_dir / AUDIO_ENCODED_ROOT_DIR_NAME / self.original_media_file.relative_dir
        ).resolve()
        self.encoded_file = (
            self.encoded_dir / f"{self.original_media_file.stem}{self._get_file_extension()}"
        )
        self.success_log_output_dir = self.encoded_dir
        self.encoded_raw_files_target_dir = (
            self.project_dir / AUDIO_ENCODED_RAW_DIR_NAME / self.original_media_file.relative_dir
        ).resolve()

        cache_dir = self.encoded_dir / ".encode_info_cache"
        self.encode_info = EncodeInfo(media_file.md5, storage_dir=cache_dir)
        if not self.encode_info.load():
            self.encode_info.dump(
                status=JobStatus.PENDING,
                ori_video_path=str(media_file.path),
            )

    def _get_file_extension(self) -> str:
        if self.encoder_codec_name == "libopus":
            return ".opus"
        if self.encoder_codec_name == "libmp3lame":
            return ".mp3"
        logger.warning(f"Unknown audio encoder '{self.encoder_codec_name}'; defaulting to .audio")
        return ".audio"

    def _set_metadata_comment(self) -> None:
        comment_data = {
            "comment_tag": AUDIO_COMMENT_ENCODED,
            "encoder_profile": "AudioOptimized",
            "target_codec": self.encoder_codec_name,
            "target_bitrate_bps": self.target_bit_rate,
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

    def encode(self) -> None:
        self._set_metadata_comment()
        self.encoded_dir.mkdir(parents=True, exist_ok=True)
        staging_path = self._staging_path_for(self.encoded_file)
        staging_path.unlink(missing_ok=True)

        cmd_list = [
            "ffmpeg",
            "-y",
            "-i",
            str(self.original_media_file.path.resolve()),
            "-vn",
            "-map",
            "0:a",
            "-c:a",
            self.encoder_codec_name,
            "-b:a",
            str(self.target_bit_rate),
            "-metadata",
            f"comment={self.encoded_comment_text}",
            str(staging_path.resolve()),
        ]
        self.encode_cmd_list = cmd_list
        logger.debug(f"AudioEncoder cmd: {format_cmd_for_log(cmd_list)}")

        self.encode_info.dump(
            status=JobStatus.ENCODING_FFMPEG_STARTED,
            ffmpeg_command=format_cmd_for_log(cmd_list),
            temp_output_path=str(self.encoded_file),
            encoder=self.encoder_codec_name,
        )

        res = run_cmd(
            cmd_list,
            src_file_for_log=self.original_media_file.path,
            error_log_dir_for_run_cmd=self.error_dir_base,
            show_cmd=__debug__,
            cmd_log_file_path=self.encoded_dir / COMMAND_TEXT,
        )

        if res and res.returncode == 0 and staging_path.is_file():
            ok, reason = self._finalize_encoded_output(
                staging_path,
                self.encoded_file,
                require_video=False,
                require_audio=True,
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
        raise EncodingException(f"AudioEncoding failed for {self.original_media_file.filename}")
