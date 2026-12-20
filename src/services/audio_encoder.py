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


def _is_channel_rematrix_reinit_error(stderr: str) -> bool:
    """Detect FFmpeg filter-reinit failures caused by corrupted AAC channel-count spikes."""
    return "Rematrix is needed between" in stderr and (
        "Error reinitializing filters" in stderr or "Failed to configure output pad" in stderr
    )


def _pan_filter_for_channels(channels: int) -> str:
    """Return a safe `pan` filter pinning corrupted frames back to the declared channel count."""
    if channels == 1:
        return "pan=mono|c0=c0"
    return "pan=stereo|c0=c0|c1=c1"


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

    def _build_command(
        self,
        output_path: Path,
        *,
        pin_channel_layout: bool = False,
    ) -> list[str]:
        """Build the FFmpeg command for encoding audio, optionally pinning channel counts."""
        cmd_list = [
            "ffmpeg",
            "-y",
            "-i",
            str(self.original_media_file.path.resolve()),
            "-vn",
            "-map",
            "0:a",
        ]
        if pin_channel_layout:
            audio_streams = self.original_media_file.audio_streams
            if len(audio_streams) > 1:
                for idx, stream in enumerate(audio_streams):
                    channels = int(stream.get("channels") or 2)
                    cmd_list.extend([f"-filter:a:{idx}", _pan_filter_for_channels(channels)])
            else:
                channels = int(audio_streams[0].get("channels") or 2) if audio_streams else 2
                cmd_list.extend(["-af", _pan_filter_for_channels(channels)])
        cmd_list.extend(
            [
                "-c:a",
                self.encoder_codec_name,
                "-b:a",
                str(self.target_bit_rate),
                "-metadata",
                f"comment={self.encoded_comment_text}",
                str(output_path.resolve()),
            ]
        )
        return cmd_list

    def _run_ffmpeg_encode(self, cmd_list: list[str]) -> Any:
        """Persist command metadata and execute FFmpeg via `run_cmd`."""
        self.encode_cmd_list = cmd_list
        logger.debug(f"AudioEncoder cmd: {format_cmd_for_log(cmd_list)}")

        self.encode_info.dump(
            status=JobStatus.ENCODING_FFMPEG_STARTED,
            ffmpeg_command=format_cmd_for_log(cmd_list),
            temp_output_path=str(self.encoded_file),
            encoder=self.encoder_codec_name,
        )

        return run_cmd(
            cmd_list,
            src_file_for_log=self.original_media_file.path,
            error_log_dir_for_run_cmd=self.error_dir_base,
            show_cmd=__debug__,
            cmd_log_file_path=self.encoded_dir / COMMAND_TEXT,
        )

    def encode(self) -> None:
        self._set_metadata_comment()
        self.encoded_dir.mkdir(parents=True, exist_ok=True)
        staging_path = self._staging_path_for(self.encoded_file)
        staging_path.unlink(missing_ok=True)

        cmd_list = self._build_command(staging_path)
        res = self._run_ffmpeg_encode(cmd_list)

        # Retry once with explicit `pan` mapping when corrupted AAC frames trigger bogus channel spikes.
        if (
            res
            and res.returncode != 0
            and _is_channel_rematrix_reinit_error(res.stderr or "")
        ):
            logger.warning(
                f"Detected corrupted channel-layout change during filter reinit for "
                f"{self.original_media_file.filename}; retrying with pinned channel mapping."
            )
            staging_path.unlink(missing_ok=True)
            fallback_cmd = self._build_command(staging_path, pin_channel_layout=True)
            res = self._run_ffmpeg_encode(fallback_cmd)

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
