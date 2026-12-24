"""Unit tests for CLI arguments, pipelines, pickling, hashing, and combined logs."""

import pickle
from pathlib import Path
from unittest.mock import patch

import yaml

from src.cli import get_args
from src.domain.media import MediaFile, parse_duration
from src.pipeline.video_pipeline import PhoneEncodingPipeline, StandardVideoPipeline
from src.services.logging_service import SuccessLog


def test_cli_parses_new_flags(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    args = get_args(
        [
            "--profile",
            "anime",
            "--preset",
            "4",
            "--lp",
            "2",
            "--vmaf",
            "94",
            "--xpsnr",
            "--target-dir",
            str(tmp_path),
            "--temp-work-dir",
            str(scratch),
        ]
    )
    assert args.profile == "anime"
    assert args.preset == 4
    assert args.lp == 2
    assert args.vmaf == 94
    assert args.xpsnr is True
    assert args.priority == "idle"
    assert args.temp_work_dir == scratch.resolve()
    assert scratch.is_dir()

    override_args = get_args(["--priority", "below_normal"])
    assert override_args.priority == "below_normal"


def test_pipeline_resolves_output_under_target_dir_and_is_picklable(tmp_path: Path) -> None:
    target = tmp_path / "media_root"
    target.mkdir()
    args = get_args(["--profile", "live", "--target-dir", str(target)])
    std_pipeline = StandardVideoPipeline(target, args)
    assert std_pipeline.encoded_dir == (target / "libsvtav1_encoded").resolve()
    pickle.dumps(std_pipeline)

    phone_args = get_args(["--iphone-specific-task", "--target-dir", str(target)])
    phone_pipeline = PhoneEncodingPipeline(target, phone_args)
    assert phone_pipeline.encoded_dir.parent == target.resolve()
    pickle.dumps(phone_pipeline)


def test_parse_duration_and_single_pass_hashes(tmp_path: Path) -> None:
    assert parse_duration("123.5") == 123.5
    assert parse_duration("01:02:03.5") == 3723.5
    assert parse_duration("05:10") == 310.0

    sample = tmp_path / "sample.mkv"
    sample.write_bytes(b"hello world")
    fake_probe = {
        "format": {"duration": "12.0", "tags": {"comment": "encoded_by_Kerasty"}},
        "streams": [{"codec_type": "video", "codec_name": "h264", "bit_rate": "500000"}],
    }
    with patch("src.domain.media.ffprobe_json", return_value=fake_probe):
        media = MediaFile(sample, project_dir=tmp_path)

    assert media.md5 == "5eb63bbbe01eeed093cb22bb8f5acdc3"
    assert len(media.sha256) == 64
    assert media.comment == "encoded_by_Kerasty"
    assert media.vbitrate == 500000


def test_success_log_combines_atomically(tmp_path: Path) -> None:
    sub = tmp_path / "libsvtav1_encoded"
    log_a = SuccessLog(sub, use_dated_filename=True)
    log_b = SuccessLog(sub, use_dated_filename=True)
    log_a.write({"ended_datetime": "20261217_12:00:00", "input_file": "b.mkv"})
    log_b.write({"ended_datetime": "20261217_11:00:00", "input_file": "a.mkv"})

    SuccessLog.generate_combined_log_yaml(tmp_path)
    combined = tmp_path / "combined_log.yaml"
    assert combined.is_file()
    entries = yaml.safe_load(combined.read_text(encoding="utf-8"))
    assert [e["input_file"] for e in entries] == ["a.mkv", "b.mkv"]
    assert [e["index"] for e in entries] == [1, 2]


def test_standard_pipeline_handles_probe_failure_without_reraise(tmp_path: Path) -> None:
    target = tmp_path / "media_root"
    target.mkdir()
    corrupt = target / "corrupt.mp4"
    corrupt.write_bytes(b"not a valid mp4")

    args = get_args(["--profile", "live", "--target-dir", str(target)])
    pipeline = StandardVideoPipeline(target, args)

    with patch("src.domain.media.ffprobe_json", side_effect=RuntimeError("moov atom not found")):
        pipeline.process_single_file(corrupt)

    moved = target / "encode_error" / "load_failed" / "corrupt.mp4"
    assert not corrupt.exists()
    assert moved.is_file()
