"""Unit tests for preprocessing state machine, encoders, and atomic finalization."""

import subprocess
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.config.common import JobStatus
from src.config.video import EncodingProfile, get_profile
from src.domain.temp_models import EncodeInfo
from src.services.audio_encoder import AudioEncoder
from src.services.phone_encoder import PhoneVideoEncoder
from src.services.preprocessing_service import PreVideoEncoder
from src.services.video_encoder import VideoEncoder


def _make_fake_media(
    tmp_path: Path,
    *,
    filename: str = "video.mkv",
    size: int = 10_000_000,
    vcodec: str = "h264",
    vbitrate: int = 2_000_000,
    comment: str = "",
    audio_streams: list[dict] | None = None,
    subtitle_streams: list[dict] | None = None,
) -> SimpleNamespace:
    file_path = tmp_path / filename
    file_path.write_bytes(b"x" * 128)
    video_stream = {
        "index": 0,
        "codec_type": "video",
        "codec_name": vcodec,
        "avg_frame_rate": "24000/1001",
    }
    return SimpleNamespace(
        path=file_path,
        project_dir=tmp_path,
        filename=filename,
        stem=file_path.stem,
        relative_dir=Path(),
        size=size,
        duration=120.0,
        comment=comment,
        video_stream_count=1,
        video_streams=[video_stream],
        audio_streams=audio_streams if audio_streams is not None else [{"index": 1, "codec_name": "aac", "sample_rate": "48000", "tags": {"language": "ja"}}],
        subtitle_streams=subtitle_streams if subtitle_streams is not None else [],
        vcodec=vcodec,
        vbitrate=vbitrate,
        md5="abc123md5",
        sha256="def456sha256",
    )


def test_encode_info_float_crf_and_tz_timestamp(tmp_path: Path) -> None:
    info = EncodeInfo("hash1", storage_dir=tmp_path)
    info.dump(status=JobStatus.CRF_SEARCH_STARTED, encoder="libsvtav1", crf=26.25)
    reloaded = EncodeInfo("hash1", storage_dir=tmp_path)
    assert reloaded.load()
    assert reloaded.crf == 26.25
    assert reloaded.status == JobStatus.CRF_SEARCH_STARTED
    assert reloaded.last_updated is not None
    assert datetime.fromisoformat(reloaded.last_updated).tzinfo is not None


def test_pre_video_encoder_marks_excluded_as_skipped(tmp_path: Path) -> None:
    media = _make_fake_media(tmp_path, vcodec="av1")
    args = SimpleNamespace(profile="default", allow_no_audio=False, temp_work_dir=None, preset=None, lp=None, vmaf=None, xpsnr=False)
    pre = PreVideoEncoder(media, args=args, project_dir=tmp_path)  # type: ignore[arg-type]
    try:
        pre.start()
        raise AssertionError("Expected FormatExcludedException")
    except Exception as exc:
        assert exc.__class__.__name__ == "FormatExcludedException"
    assert pre.encode_info_handler.status == JobStatus.SKIPPED


def test_und_audio_triggers_whisper_detection(tmp_path: Path) -> None:
    audio_streams = [
        {"index": 1, "codec_name": "aac", "sample_rate": "48000", "tags": {"language": "fra"}},
        {"index": 2, "codec_name": "aac", "sample_rate": "48000", "tags": {"language": "und"}},
    ]
    media = _make_fake_media(tmp_path, audio_streams=audio_streams)
    args = SimpleNamespace(profile="default", allow_no_audio=False, temp_work_dir=None, preset=None, lp=None, vmaf=None, xpsnr=False)
    pre = PreVideoEncoder(media, args=args, project_dir=tmp_path)  # type: ignore[arg-type]
    with patch("src.services.preprocessing_service.detect_audio_language_multi_segments", return_value="ja") as mock_detect:
        pre._select_output_audio_streams()
        mock_detect.assert_called_once()
    assert [s["index"] for s in pre.output_audio_streams] == [2]


def test_video_encoder_command_flags_and_bitmap_mkv(tmp_path: Path) -> None:
    media = _make_fake_media(
        tmp_path,
        audio_streams=[
            {
                "index": 1,
                "codec_name": "flac",
                "channels": 2,
                "bit_rate": "N/A",
                "sample_rate": "48000",
                "tags": {"language": "ja"},
            }
        ],
        subtitle_streams=[
            {"index": 2, "codec_name": "hdmv_pgs_subtitle", "tags": {"language": "ja"}}
        ],
    )
    profile = EncodingProfile(
        name="anime",
        preset=4,
        pix_fmt="yuv420p10le",
        svtav1_params={"tune": 0, "scd": 1},
        lp=2,
    )
    args = SimpleNamespace(manual_mode=True, move_raw_file=False, keep_mtime=False, profile="anime", preset=None, lp=None, vmaf=None, xpsnr=False)
    enc = VideoEncoder(media, args=args, profile=profile, project_dir=tmp_path)  # type: ignore[arg-type]
    enc.pre_encoder.output_video_streams = media.video_streams
    enc.pre_encoder.output_audio_streams = media.audio_streams
    enc.pre_encoder.output_subtitle_streams = media.subtitle_streams
    enc.encoder_codec_name = "libsvtav1"
    enc.crf = 27.5
    enc.encoded_file = enc.encoded_dir / "video.mkv"
    assert enc._requires_mkv_container()

    cmd = enc._build_encode_command(enc._staging_path_for(enc.encoded_file))
    assert "-r" not in cmd
    assert "-fps_mode" in cmd and cmd[cmd.index("-fps_mode") + 1] == "passthrough"
    assert "-preset" in cmd and cmd[cmd.index("-preset") + 1] == "4"
    assert "-pix_fmt" in cmd and cmd[cmd.index("-pix_fmt") + 1] == "yuv420p10le"
    assert "-svtav1-params" in cmd and "lp=2" in cmd[cmd.index("-svtav1-params") + 1]
    assert "-crf" in cmd and cmd[cmd.index("-crf") + 1] == "27.5"
    assert "-c:a:0" in cmd and cmd[cmd.index("-c:a:0") + 1] == "libopus"
    assert "-c:s:0" in cmd and cmd[cmd.index("-c:s:0") + 1] == "copy"


def test_video_encoder_atomic_finalize_and_oversized_retry(tmp_path: Path) -> None:
    media = _make_fake_media(tmp_path, size=1000)
    args = SimpleNamespace(manual_mode=True, move_raw_file=False, keep_mtime=False, profile="default", preset=None, lp=None, vmaf=None, xpsnr=False)
    enc = VideoEncoder(media, args=args, project_dir=tmp_path)  # type: ignore[arg-type]
    enc.pre_encoder.output_video_streams = media.video_streams
    enc.pre_encoder.output_audio_streams = media.audio_streams
    enc.encoder_codec_name = "libsvtav1"
    enc.crf = 26.0
    enc.encoded_file = enc.encoded_dir / "video.mp4"

    call_count = 0

    def fake_run_cmd(cmd_list, **_kwargs):
        nonlocal call_count
        call_count += 1
        out_path = Path(cmd_list[-1])
        out_path.parent.mkdir(parents=True, exist_ok=True)
        # First attempt exceeds source size (1000 bytes); second attempt is smaller.
        out_path.write_bytes(b"a" * (1500 if call_count == 1 else 600))
        return subprocess.CompletedProcess(args=cmd_list, returncode=0, stdout="", stderr="")

    with (
        patch("src.services.video_encoder.run_cmd", side_effect=fake_run_cmd),
        patch("src.services.encoder_base.probe_output_file", return_value=(True, "OK")),
    ):
        enc._ffmpeg_encode_video()

    assert call_count == 2
    assert enc.crf is not None and enc.crf > 26.0
    assert enc.encoded_file.is_file()
    assert not enc._staging_path_for(enc.encoded_file).exists()
    assert enc.encoded_size == 600


def test_phone_and_audio_encoders_use_bps_and_staging(tmp_path: Path) -> None:
    media = _make_fake_media(tmp_path, filename="clip.mp4")
    args = SimpleNamespace(move_raw_file=False, keep_mtime=False)
    phone_profile = get_profile("iphone_video")
    phone = PhoneVideoEncoder(media, args=args, profile=phone_profile, project_dir=tmp_path)  # type: ignore[arg-type]
    cmd = phone._build_command(phone._staging_path_for(phone.encoded_file))
    assert cmd[cmd.index("-b:v") + 1] == "30000"
    assert cmd[cmd.index("-b:a") + 1] == "50000"

    audio_media = _make_fake_media(tmp_path, filename="book.flac")
    audio_enc = AudioEncoder(audio_media, target_bit_rate=50_000, args=args, project_dir=tmp_path)  # type: ignore[arg-type]

    def fake_audio_run(cmd_list, **_kwargs):
        out_path = Path(cmd_list[-1])
        out_path.write_bytes(b"opus")
        return subprocess.CompletedProcess(args=cmd_list, returncode=0, stdout="", stderr="")

    with (
        patch("src.services.audio_encoder.run_cmd", side_effect=fake_audio_run),
        patch("src.services.encoder_base.probe_output_file", return_value=(True, "OK")),
    ):
        audio_enc.encode()

    assert audio_enc.encoded_file.is_file()
    assert not audio_enc._staging_path_for(audio_enc.encoded_file).exists()
