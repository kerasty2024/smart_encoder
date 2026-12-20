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


def test_audio_encoder_retries_with_pan_on_channel_rematrix_reinit_error(tmp_path: Path) -> None:
    args = SimpleNamespace(move_raw_file=False, keep_mtime=False)
    stereo_media = _make_fake_media(
        tmp_path,
        filename="book_stereo.m4b",
        audio_streams=[{"index": 0, "codec_name": "aac", "channels": 2, "sample_rate": "22050"}],
    )
    stereo_enc = AudioEncoder(stereo_media, target_bit_rate=50_000, args=args, project_dir=tmp_path)  # type: ignore[arg-type]

    seen_cmds: list[list[str]] = []

    def fake_run(cmd_list, **_kwargs):
        seen_cmds.append(cmd_list)
        if len(seen_cmds) == 1:
            return subprocess.CompletedProcess(
                args=cmd_list,
                returncode=4294967274,
                stdout="",
                stderr=(
                    "[auto_aresample_0 @ 0x1] [SWR @ 0x2] Rematrix is needed between 45 channels "
                    "and stereo but there is not enough information to do it\n"
                    "[af#0:0 @ 0x3] Error reinitializing filters!\n"
                    "[af#0:0 @ 0x3] Terminating thread with return code -22 (Invalid argument)\n"
                ),
            )
        Path(cmd_list[-1]).write_bytes(b"opus")
        return subprocess.CompletedProcess(args=cmd_list, returncode=0, stdout="", stderr="")

    with (
        patch("src.services.audio_encoder.run_cmd", side_effect=fake_run),
        patch("src.services.encoder_base.probe_output_file", return_value=(True, "OK")),
    ):
        stereo_enc.encode()

    assert len(seen_cmds) == 2
    assert "-af" not in seen_cmds[0]
    assert "-af" in seen_cmds[1]
    assert seen_cmds[1][seen_cmds[1].index("-af") + 1] == "pan=stereo|c0=c0|c1=c1"
    assert stereo_enc.encoded_file.is_file()

    mono_media = _make_fake_media(
        tmp_path,
        filename="book_mono.m4b",
        audio_streams=[{"index": 0, "codec_name": "aac", "channels": 1, "sample_rate": "22050"}],
    )
    mono_enc = AudioEncoder(mono_media, target_bit_rate=50_000, args=args, project_dir=tmp_path)  # type: ignore[arg-type]
    mono_cmd = mono_enc._build_command(mono_enc._staging_path_for(mono_enc.encoded_file), pin_channel_layout=True)
    assert mono_cmd[mono_cmd.index("-af") + 1] == "pan=mono|c0=c0"

    multi_media = _make_fake_media(
        tmp_path,
        filename="book_multi.m4b",
        audio_streams=[
            {"index": 0, "codec_name": "aac", "channels": 1, "sample_rate": "22050"},
            {"index": 1, "codec_name": "aac", "channels": 2, "sample_rate": "44100"},
        ],
    )
    multi_enc = AudioEncoder(multi_media, target_bit_rate=50_000, args=args, project_dir=tmp_path)  # type: ignore[arg-type]
    multi_cmd = multi_enc._build_command(multi_enc._staging_path_for(multi_enc.encoded_file), pin_channel_layout=True)
    assert multi_cmd[multi_cmd.index("-filter:a:0") + 1] == "pan=mono|c0=c0"
    assert multi_cmd[multi_cmd.index("-filter:a:1") + 1] == "pan=stereo|c0=c0|c1=c1"


def test_audio_encoder_does_not_retry_unrelated_errors(tmp_path: Path) -> None:
    args = SimpleNamespace(move_raw_file=False, keep_mtime=False)
    media = _make_fake_media(
        tmp_path,
        filename="book_other_err.m4b",
        audio_streams=[{"index": 0, "codec_name": "aac", "channels": 2, "sample_rate": "22050"}],
    )
    enc = AudioEncoder(media, target_bit_rate=50_000, args=args, project_dir=tmp_path)  # type: ignore[arg-type]

    calls = 0

    def fake_run(cmd_list, **_kwargs):
        nonlocal calls
        calls += 1
        return subprocess.CompletedProcess(
            args=cmd_list,
            returncode=1,
            stdout="",
            stderr="Permission denied",
        )

    with patch("src.services.audio_encoder.run_cmd", side_effect=fake_run):
        try:
            enc.encode()
            raise AssertionError("Expected EncodingException")
        except Exception as exc:
            assert exc.__class__.__name__ == "EncodingException"

    assert calls == 1


def test_cleanup_empty_error_dirs_preserves_error_logs(tmp_path: Path) -> None:
    from src.services.file_processing_service import cleanup_empty_error_dirs

    log_dir = tmp_path / "encode_error" / "ffmpeg_rc_4294967274" / "sub"
    log_dir.mkdir(parents=True)
    log_file = log_dir / "error.txt"
    log_file.write_text("details", encoding="utf-8")

    empty_dir = tmp_path / "encode_error" / "empty_bucket" / "nested"
    empty_dir.mkdir(parents=True)

    cleanup_empty_error_dirs(tmp_path)

    assert log_file.is_file()
    assert not (tmp_path / "encode_error" / "empty_bucket").exists()


def test_failed_action_logs_tail_and_writes_full_stderr(tmp_path: Path) -> None:
    args = SimpleNamespace(move_raw_file=False, keep_mtime=False)
    media = _make_fake_media(
        tmp_path,
        filename="book_long_err.m4b",
        audio_streams=[{"index": 0, "codec_name": "aac", "channels": 2, "sample_rate": "22050"}],
    )
    enc = AudioEncoder(media, target_bit_rate=50_000, args=args, project_dir=tmp_path)  # type: ignore[arg-type]
    stderr_lines = ["ffmpeg version 2026-03-15"] + [f"noise line {i}" for i in range(100)] + ["FATAL: root cause here"]
    full_stderr = "\n".join(stderr_lines)

    logged_messages: list[str] = []
    with patch("src.services.encoder_base.logger.error", side_effect=lambda msg, *_a, **_kw: logged_messages.append(msg)):
        enc.failed_action("", full_stderr, 4294967274, is_retryable_error=True)

    error_txt = tmp_path / "encode_error" / "ffmpeg_rc_4294967274" / "error.txt"
    assert error_txt.is_file()
    saved = error_txt.read_text(encoding="utf-8")
    assert "noise line 0" in saved
    assert "FATAL: root cause here" in saved
    assert any("FATAL: root cause here" in m for m in logged_messages)
    assert any("truncated" in m for m in logged_messages)


def test_video_encoder_marks_unrecoverable_input_permanent_and_moves_file(tmp_path: Path) -> None:
    import pytest

    from src.config.common import JobStatus
    from src.domain.exceptions import EncodingException

    media = _make_fake_media(tmp_path, filename="broken.mp4", size=1000)
    args = SimpleNamespace(
        manual_mode=True,
        move_raw_file=False,
        keep_mtime=False,
        profile="default",
        preset=None,
        lp=None,
        vmaf=None,
        xpsnr=False,
    )
    enc = VideoEncoder(media, args=args, project_dir=tmp_path)  # type: ignore[arg-type]
    enc.pre_encoder.output_video_streams = media.video_streams
    enc.pre_encoder.output_audio_streams = media.audio_streams
    enc.encoder_codec_name = "libsvtav1"
    enc.crf = 26.0
    enc.encoded_file = enc.encoded_dir / "broken.mp4"

    call_count = 0

    def fake_run_cmd(cmd_list, **_kwargs):
        nonlocal call_count
        call_count += 1
        stderr = (
            "[vf#0:0] Cannot determine format of input 0:0 after EOF\n"
            "[vf#0:0] Task finished with error code: -1094995529 (Invalid data found when processing input)\n"
        )
        return subprocess.CompletedProcess(args=cmd_list, returncode=3199971767, stdout="", stderr=stderr)

    with patch("src.services.video_encoder.run_cmd", side_effect=fake_run_cmd):
        with pytest.raises(EncodingException):
            enc._ffmpeg_encode_video()

    assert call_count == 1
    assert enc.encode_info.status == JobStatus.ERROR_PERMANENT
    moved = tmp_path / "encode_error" / "ffmpeg_permanent_error" / "broken.mp4"
    assert moved.is_file()
    assert not media.path.exists()
    error_txt = tmp_path / "encode_error" / "ffmpeg_rc_3199971767" / "error.txt"
    assert error_txt.is_file()
