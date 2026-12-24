"""Unit tests for `ab-av1` v0.12 command builders, parsers, and `ffprobe` verification."""

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from src.config.common import ProcessPriority
from src.config.video import EncodingProfile
from src.domain.exceptions import CRFSearchFailedException
from src.utils import ffmpeg_utils
from src.utils.ffmpeg_utils import (
    AbAv1Capabilities,
    build_ab_av1_crf_search_cmd,
    build_svtav1_params,
    get_subprocess_priority,
    parse_ab_av1_output,
    probe_output_file,
    run_cmd,
    set_subprocess_priority,
)
from src.utils.module_updater import Modules


def test_build_svtav1_params_clamps_lp() -> None:
    profile = EncodingProfile(
        name="t",
        lp=0,
        svtav1_params={"tune": 0, "scd": 1, "lp": 0},
    )
    assert build_svtav1_params(profile) == "tune=0:scd=1"
    assert build_svtav1_params(profile, lp_override=2) == "tune=0:scd=1:lp=2"
    assert build_svtav1_params(profile, lp_override=99) == "tune=0:scd=1:lp=6"


def test_build_ab_av1_crf_search_cmd_json_and_xpsnr(tmp_path: Path) -> None:
    video = tmp_path / "sample.mkv"
    video.write_bytes(b"0")
    profile = EncodingProfile(
        name="anime",
        preset=4,
        pix_fmt="yuv420p10le",
        target_vmaf=95,
        target_xpsnr=42,
        svtav1_params={"tune": 0, "enable-overlays": 1},
    )
    caps = AbAv1Capabilities(
        has_preset=True,
        has_pix_format=True,
        has_svt=True,
        has_enc=True,
        has_stdout_format=True,
        has_min_xpsnr=True,
        has_xpsnr_pix_format=True,
        has_temp_dir=True,
    )
    cmd = build_ab_av1_crf_search_cmd(
        input_path=video,
        profile=profile,
        caps=caps,
        lp_override=2,
        temp_dir=tmp_path,
    )
    assert "--preset" in cmd and cmd[cmd.index("--preset") + 1] == "4"
    assert "--pix-format" in cmd and cmd[cmd.index("--pix-format") + 1] == "yuv420p10le"
    assert "--svt" in cmd and "lp=2" in cmd[cmd.index("--svt") + 1]
    assert "--stdout-format" in cmd and cmd[cmd.index("--stdout-format") + 1] == "json"
    assert "--min-vmaf" in cmd and cmd[cmd.index("--min-vmaf") + 1] == "95"

    xpsnr_caps = AbAv1Capabilities(
        has_preset=True,
        has_pix_format=True,
        has_svt=False,
        has_enc=True,
        has_stdout_format=False,
        has_min_xpsnr=True,
        has_xpsnr_pix_format=True,
        has_temp_dir=False,
    )
    xpsnr_cmd = build_ab_av1_crf_search_cmd(
        input_path=video,
        profile=profile,
        caps=xpsnr_caps,
        use_xpsnr=True,
    )
    assert "--min-xpsnr" in xpsnr_cmd
    assert "--xpsnr-pix-format" in xpsnr_cmd
    assert "--enc" in xpsnr_cmd


def test_parse_ab_av1_output_json_ndjson_and_text() -> None:
    ndjson = "\n".join(
        [
            '{"stage": "sample", "crf": 32.0}',
            '{"crf": 27.25, "predicted_encode_percent": 41.8, "vmaf": 95.3}',
        ]
    )
    parsed_json = parse_ab_av1_output(ndjson, max_encoded_percent=97)
    assert parsed_json.crf == 27.25
    assert parsed_json.percent == 41.8
    assert parsed_json.metric_name == "vmaf"
    assert parsed_json.metric_score == 95.3

    text_out = "crf 29.50 VMAF 95.12 predicted video stream size 210 MiB (54.2%)"
    parsed_text = parse_ab_av1_output(text_out, max_encoded_percent=97)
    assert parsed_text.crf == 29.5
    assert parsed_text.percent == 54.2

    with pytest.raises(CRFSearchFailedException):
        parse_ab_av1_output('{"crf": 0, "percent": 50}', max_encoded_percent=97)
    with pytest.raises(CRFSearchFailedException):
        parse_ab_av1_output("no useful output here", max_encoded_percent=97)


def test_probe_output_file_validation(tmp_path: Path) -> None:
    out_file = tmp_path / "out.mp4"
    out_file.write_bytes(b"data")

    good_probe = {
        "format": {"duration": "120.5"},
        "streams": [{"codec_type": "video"}, {"codec_type": "audio"}],
    }
    with patch.object(ffmpeg_utils, "ffprobe_json", return_value=good_probe):
        ok, msg = probe_output_file(120.0, out_file, require_video=True, require_audio=True)
        assert ok and msg == "OK"

    bad_dur = {"format": {"duration": "90.0"}, "streams": [{"codec_type": "video"}]}
    with patch.object(ffmpeg_utils, "ffprobe_json", return_value=bad_dur):
        ok, msg = probe_output_file(120.0, out_file, require_video=True)
        assert not ok and "Duration mismatch" in msg

    no_video = {"format": {"duration": "120.0"}, "streams": [{"codec_type": "audio"}]}
    with patch.object(ffmpeg_utils, "ffprobe_json", return_value=no_video):
        ok, msg = probe_output_file(120.0, out_file, require_video=True)
        assert not ok and "missing a video stream" in msg


def test_modules_resolve_executable_prefers_configured_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_bin = tmp_path / "ffmpeg"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr("src.utils.module_updater.MODULE_PATH", tmp_path)
    monkeypatch.setattr("src.utils.module_updater.sys.platform", "linux")
    assert Modules.resolve_executable("ffmpeg") == str(fake_bin)


def test_ffprobe_json_parses_subprocess_stdout(tmp_path: Path) -> None:
    sample = tmp_path / "a.mkv"
    sample.write_bytes(b"x")
    payload = {"format": {"duration": "10.0"}, "streams": []}
    completed = subprocess.CompletedProcess(
        args=["ffprobe"], returncode=0, stdout=json.dumps(payload), stderr=""
    )
    with patch.object(ffmpeg_utils, "run_cmd", return_value=completed):
        assert ffmpeg_utils.ffprobe_json(sample) == payload


def test_run_cmd_applies_windows_priority_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    original = get_subprocess_priority()
    captured: dict[str, object] = {}

    class DummyProc:
        returncode = 0

        def communicate(self, timeout=None):
            return ("ok", "")

    def fake_popen(cmd, **kwargs):
        captured.update(kwargs)
        return DummyProc()

    try:
        set_subprocess_priority(ProcessPriority.IDLE)
        monkeypatch.setattr(ffmpeg_utils.sys, "platform", "win32")
        monkeypatch.setattr(ffmpeg_utils.subprocess, "IDLE_PRIORITY_CLASS", 0x40, raising=False)
        monkeypatch.setattr(
            ffmpeg_utils.subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0x4000, raising=False
        )
        monkeypatch.setattr(ffmpeg_utils.subprocess, "Popen", fake_popen)

        run_cmd(["echo", "hi"])
        assert captured.get("creationflags") == 0x40

        captured.clear()
        run_cmd(["echo", "hi"], priority=ProcessPriority.BELOW_NORMAL)
        assert captured.get("creationflags") == 0x4000
    finally:
        set_subprocess_priority(original)
