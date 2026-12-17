"""Domain model representing a media file and its ffprobe metadata."""

import hashlib
import re
import shutil
from pathlib import Path
from pprint import pformat
from typing import Any

from loguru import logger

from ..config.common import get_error_dirs
from ..utils.ffmpeg_utils import ffprobe_json
from ..utils.io_utils import append_text_locked, safe_int, strip_qb_from_name
from .exceptions import MediaFileException, NoDurationFoundException

_HASH_CHUNK_SIZE = 1024 * 1024  # 1 MiB


def parse_duration(duration_str: str) -> float:
    """Parse seconds (`'3600.5'`) or timecode (`'HH:MM:SS.sss'`) into float seconds."""
    try:
        return float(duration_str)
    except ValueError:
        pattern = r"(?:(\d{1,2}):)?(\d{1,2}):(\d{1,2}(?:\.\d+)?)"
        match = re.fullmatch(pattern, duration_str.strip())
        if match:
            hours_str, minutes_str, seconds_str = match.groups()
            hours = int(hours_str) if hours_str else 0
            minutes = int(minutes_str)
            seconds = float(seconds_str)
            return float(hours * 3600 + minutes * 60 + seconds)
        logger.warning(f"Could not parse duration string: {duration_str}")
    return 0.0


class MediaFile:
    """Probe and expose metadata and hashes for a single media file."""

    def __init__(self, path: Path, project_dir: Path | None = None):
        if not path.exists():
            logger.error(f"MediaFile initialization error: File does not exist at {path}")
            raise FileNotFoundError(f"Media file not found: {path}")

        self.path: Path = path.resolve()
        self.project_dir: Path = (project_dir or Path.cwd()).resolve()
        self.filename: str = self.path.name
        self.stem: str = self._get_clean_stem()

        try:
            self.relative_dir: Path = self.path.parent.relative_to(self.project_dir)
        except ValueError:
            logger.warning(
                f"File {self.path} is not under project_dir {self.project_dir}; using parent folder name."
            )
            self.relative_dir = Path(self.path.parent.name)

        self.size: int = self.path.stat().st_size
        self.probe: dict[str, Any] | None = None
        self.duration: float = 0.0
        self.comment: str = ""
        self.video_stream_count: int = 0
        self.video_streams: list[dict[str, Any]] = []
        self.audio_streams: list[dict[str, Any]] = []
        self.subtitle_streams: list[dict[str, Any]] = []
        self.vcodec: str = ""
        self.vbitrate: int = 0
        self.md5: str = ""
        self.sha256: str = ""

        error_dirs = get_error_dirs(self.project_dir)
        self.load_failed_dir: Path = error_dirs.load_failed / self.relative_dir
        self.load_failed_log: Path = error_dirs.load_failed_log

        try:
            self.set_probe()
            if not self.probe:
                raise MediaFileException(f"Probe returned no metadata for {self.path}")
            self.set_duration()
            self.set_comment()
            self.set_video_stream_count()
            self.set_vcodec()
            self.set_vbitrate()
            self.set_streams()
            self.set_hashes()
        except NoDurationFoundException:
            logger.error(f"Critical error (no duration) for {self.path}")
            self.handle_load_failure(reason="NoDurationFound")
            raise
        except MediaFileException:
            self.handle_load_failure(reason="ffprobeError")
            raise
        except Exception as exc:
            logger.error(f"Unexpected error initializing MediaFile for {self.path}: {exc}")
            self.handle_load_failure(reason="UnexpectedInitError")
            raise MediaFileException(f"Unexpected error for {self.path}: {exc}") from exc

    def _get_clean_stem(self) -> str:
        """Return stem with any `.!qb` markers removed case-insensitively."""
        cleaned_name = strip_qb_from_name(self.filename)
        return Path(cleaned_name).stem

    def set_hashes(self) -> None:
        """Compute MD5 and SHA256 in a single sequential read pass."""
        if not self.path.exists():
            logger.warning(f"Cannot compute hashes; file missing: {self.path}")
            return
        md5_hasher = hashlib.md5()
        sha256_hasher = hashlib.sha256()
        try:
            with self.path.open("rb") as handle:
                while chunk := handle.read(_HASH_CHUNK_SIZE):
                    md5_hasher.update(chunk)
                    sha256_hasher.update(chunk)
            self.md5 = md5_hasher.hexdigest()
            self.sha256 = sha256_hasher.hexdigest()
        except OSError as exc:
            logger.error(f"Error calculating hashes for {self.path}: {exc}")
            self.md5 = "error"
            self.sha256 = "error"

    def set_probe(self) -> None:
        """Populate `self.probe` via `ffprobe` JSON output."""
        if not self.path.exists():
            logger.warning(f"Probe skipped; file missing: {self.path}")
            self.probe = None
            return
        try:
            self.probe = ffprobe_json(self.path)
            logger.debug(f"Probe data for {self.filename}:\n{pformat(self.probe)}")
        except Exception as exc:
            logger.error(f"ffprobe failed for {self.path}: {exc}")
            self.probe = None
            raise MediaFileException(f"Failed to probe media file {self.path}: {exc}") from exc

    def handle_load_failure(self, reason: str = "UnknownProbeFailure") -> None:
        """Move unreadable media files to `load_failed`, skipping locked files safely."""
        if not self.path.exists():
            return

        self.load_failed_dir.mkdir(parents=True, exist_ok=True)
        try:
            target_path = self.load_failed_dir / self.filename
            counter = 0
            while target_path.exists():
                counter += 1
                target_path = self.load_failed_dir / f"{self.path.stem}_{counter}{self.path.suffix}"

            shutil.move(str(self.path), str(target_path))
            logger.info(f"Moved unreadable file {self.filename} -> {target_path} ({reason})")
            append_text_locked(
                self.load_failed_log,
                f"Original: {self.path}, Moved to: {target_path}, Reason: {reason}\n",
            )
        except PermissionError as exc:
            logger.warning(f"File appears locked; not moving {self.path}: {exc}")
        except OSError as exc:
            logger.error(f"OSError moving failed file {self.filename} to {self.load_failed_dir}: {exc}")

    def get_unique_path(self, directory: Path) -> Path:
        """Return a collision-free file path inside `directory`."""
        target_path = directory / self.path.name
        if not target_path.exists():
            return target_path

        base, ext = self.path.stem, self.path.suffix
        for i in range(1, 10001):
            candidate = directory / f"{base}_{i}{ext}"
            if not candidate.exists():
                return candidate
        raise RuntimeError(f"Cannot generate a unique filename in {directory} for {self.path.name}")

    def set_duration(self) -> None:
        """Extract positive duration from format, stream, or frame-count metadata."""
        if not self.probe:
            raise NoDurationFoundException(f"No probe data to determine duration for {self.path}")

        duration_val = (self.probe.get("format") or {}).get("duration")
        if not duration_val:
            for stream in self.probe.get("streams") or []:
                if stream.get("duration") is not None:
                    duration_val = stream["duration"]
                    break

        if duration_val is not None:
            self.duration = parse_duration(str(duration_val))
        else:
            logger.warning(f"Primary duration missing for {self.filename}; falling back to frame math.")
            self.duration = self._calculate_duration_from_video_stream_data()

        if self.duration <= 0:
            raise NoDurationFoundException(
                f"No valid positive duration found for {self.path} (got {self.duration})"
            )

    def _calculate_duration_from_video_stream_data(self) -> float:
        """Estimate duration from `nb_frames / avg_frame_rate`."""
        if not self.probe:
            return 0.0
        video_stream = next(
            (s for s in self.probe.get("streams") or [] if s.get("codec_type") == "video"),
            None,
        )
        if not video_stream:
            return 0.0

        nb_frames = safe_int(video_stream.get("nb_frames"), 0)
        avg_fps_str = str(video_stream.get("avg_frame_rate", "0/0"))
        if nb_frames <= 0 or "/" not in avg_fps_str:
            return 0.0

        try:
            num_str, den_str = avg_fps_str.split("/", maxsplit=1)
            num, den = int(num_str), int(den_str)
            if num <= 0 or den <= 0:
                return 0.0
            return nb_frames / (num / den)
        except (ValueError, ZeroDivisionError):
            return 0.0

    def set_comment(self) -> None:
        """Read the container `comment` tag used for already-encoded detection."""
        if not self.probe:
            return
        tags = (self.probe.get("format") or {}).get("tags") or {}
        self.comment = str(tags.get("comment") or tags.get("COMMENT") or "")

    def set_video_stream_count(self) -> None:
        """Count video streams present in probe metadata."""
        if not self.probe:
            return
        self.video_stream_count = sum(
            1 for stream in self.probe.get("streams") or [] if stream.get("codec_type") == "video"
        )

    def set_vcodec(self) -> None:
        """Record the lowercased codec name of the first video stream."""
        if not self.probe:
            return
        for stream in self.probe.get("streams") or []:
            if stream.get("codec_type") == "video":
                self.vcodec = str(stream.get("codec_name", "")).lower()
                return
        self.vcodec = ""

    def set_vbitrate(self) -> None:
        """Record first video stream bitrate in bps, falling back to file size / duration."""
        if not self.probe:
            return
        video_stream = next(
            (s for s in self.probe.get("streams") or [] if s.get("codec_type") == "video"),
            None,
        )
        if not video_stream:
            self.vbitrate = 0
            return

        stream_bitrate = safe_int(video_stream.get("bit_rate"), 0)
        if stream_bitrate > 0:
            self.vbitrate = stream_bitrate
        elif self.duration > 0:
            self.vbitrate = int(8 * self.size / self.duration)

    def set_streams(self) -> None:
        """Partition probe streams into video, audio, and subtitle lists."""
        if not self.probe:
            return
        self.video_streams = []
        self.audio_streams = []
        self.subtitle_streams = []

        for stream in self.probe.get("streams") or []:
            codec_type = stream.get("codec_type")
            if codec_type == "video":
                self.video_streams.append(stream)
            elif codec_type == "audio":
                self.audio_streams.append(stream)
            elif codec_type == "subtitle":
                self.subtitle_streams.append(stream)
            elif codec_type not in {"data", "attachment"}:
                logger.warning(f"Unhandled stream type '{codec_type}' in {self.filename}")
