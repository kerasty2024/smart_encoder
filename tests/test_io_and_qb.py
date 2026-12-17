"""Unit tests for IO utilities and `.!qb` cleanup in file discovery."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml

from src.services.file_processing_service import ProcessAudioFiles, ProcessVideoFiles
from src.utils.io_utils import (
    append_text_locked,
    atomic_write_text,
    atomic_write_yaml,
    format_crf,
    has_qb_marker,
    safe_int,
    strip_qb_from_name,
)


def test_strip_and_detect_qb_markers() -> None:
    assert has_qb_marker("movie.mkv.!qB")
    assert has_qb_marker("movie.!qb.mp4")
    assert not has_qb_marker("movie.mkv")
    assert strip_qb_from_name("movie.mkv.!qB") == "movie.mkv"
    assert strip_qb_from_name("movie.!qb.mp4") == "movie.mp4"
    assert strip_qb_from_name("MOVIE.!QB.MKV") == "MOVIE.MKV"
    assert strip_qb_from_name(".!qb") == ".!qb"


def test_format_crf_and_safe_int() -> None:
    assert format_crf(26) == "26"
    assert format_crf(26.0) == "26"
    assert format_crf(26.25) == "26.25"
    assert format_crf(26.50) == "26.5"
    assert safe_int("N/A", 0) == 0
    assert safe_int(None, 42) == 42
    assert safe_int("192000", 0) == 192000
    assert safe_int("48000.0", 0) == 48000


def test_atomic_writes_and_locked_append(tmp_path: Path) -> None:
    text_file = tmp_path / "nested" / "note.txt"
    atomic_write_text(text_file, "hello")
    assert text_file.read_text(encoding="utf-8") == "hello"
    assert list(text_file.parent.glob("*.tmp")) == []

    yaml_file = tmp_path / "state.yaml"
    atomic_write_yaml(yaml_file, {"crf": 25.5, "ok": True})
    loaded = yaml.safe_load(yaml_file.read_text(encoding="utf-8"))
    assert loaded == {"crf": 25.5, "ok": True}

    log_file = tmp_path / "cmd.txt"
    append_text_locked(log_file, "line1\n")
    append_text_locked(log_file, "line2\n")
    assert log_file.read_text(encoding="utf-8") == "line1\nline2\n"


def test_qb_stripped_even_with_not_rename(tmp_path: Path) -> None:
    trailing = tmp_path / "clip1.mkv.!qB"
    embedded = tmp_path / "clip2.!qb.mp4"
    audio = tmp_path / "track1.flac.!qb"
    trailing.write_bytes(b"v1")
    embedded.write_bytes(b"v2")
    audio.write_bytes(b"a1")

    args = SimpleNamespace(not_rename=True, manual_mode=False)
    video_proc = ProcessVideoFiles(tmp_path, args=args)
    assert sorted(p.name for p in video_proc.files) == ["clip1.mkv", "clip2.mp4"]
    assert (tmp_path / "clip1.mkv").is_file()
    assert (tmp_path / "clip2.mp4").is_file()
    assert not trailing.exists()
    assert not embedded.exists()

    audio_proc = ProcessAudioFiles(tmp_path, args=args)
    assert [p.name for p in audio_proc.files] == ["track1.flac"]
    assert (tmp_path / "track1.flac").is_file()


def test_qb_collision_and_locked_file_handling(tmp_path: Path) -> None:
    existing = tmp_path / "dup.mkv"
    duplicate_qb = tmp_path / "dup.mkv.!qb"
    locked_qb = tmp_path / "downloading.mkv.!qb"
    existing.write_bytes(b"good")
    duplicate_qb.write_bytes(b"dup")
    locked_qb.write_bytes(b"partial")

    orig_rename = Path.rename

    def fake_rename(self: Path, target: Path) -> Path:
        if self == locked_qb:
            raise PermissionError("file in use")
        return orig_rename(self, target)

    args = SimpleNamespace(not_rename=True, manual_mode=False)
    with patch.object(Path, "rename", autospec=True, side_effect=fake_rename):
        proc = ProcessVideoFiles(tmp_path, args=args)

    names = sorted(p.name for p in proc.files)
    assert names == ["dup.mkv", "dup.mkv.!qb"]
    assert existing.read_bytes() == b"good"
    assert duplicate_qb.exists()
    assert locked_qb.exists()
