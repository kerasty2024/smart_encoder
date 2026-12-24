"""Unit tests for configuration loading, profile merging, and exception hierarchy."""

from pathlib import Path

import pytest

from src.config.common import (
    ERROR_DIR_NAME,
    LANGUAGE_WORDS,
    ProcessPriority,
    get_error_dirs,
    parse_process_priority,
)
from src.config.video import get_profile, load_profiles
from src.domain.exceptions import (
    BitRateTooLowException,
    FileAlreadyEncodedException,
    FileOversizedException,
    FormatExcludedException,
    NoAudioStreamException,
    NoStreamsFoundException,
    SkippedFileException,
)


def test_language_words_excludes_und() -> None:
    assert "und" not in LANGUAGE_WORDS
    assert "ja" in LANGUAGE_WORDS
    assert "en" in LANGUAGE_WORDS


def test_skip_exceptions_inherit_skipped_file_exception() -> None:
    for exc_cls in (
        FileAlreadyEncodedException,
        FileOversizedException,
        BitRateTooLowException,
        FormatExcludedException,
        NoStreamsFoundException,
    ):
        assert issubclass(exc_cls, SkippedFileException)
    assert not issubclass(NoAudioStreamException, SkippedFileException)


def test_get_error_dirs_uses_project_dir(tmp_path: Path) -> None:
    dirs = get_error_dirs(tmp_path)
    assert dirs.base == (tmp_path / ERROR_DIR_NAME).resolve()
    assert dirs.no_duration == dirs.base / "no_duration_found"
    assert dirs.oversized == dirs.base / "oversized_unfixable"


def test_load_profiles_merges_user_overrides() -> None:
    overrides = {
        "profiles": {
            "anime": {"preset": 6, "lp": 2, "svtav1_params": {"film-grain": 1}},
            "custom": {"encoder": "libsvtav1", "preset": 7, "target_vmaf": 92},
        }
    }
    profiles = load_profiles(user_config=overrides)
    anime = profiles["anime"]
    assert anime.preset == 6
    assert anime.lp == 2
    assert anime.svtav1_params["tune"] == 0
    assert anime.svtav1_params["film-grain"] == 1
    assert profiles["custom"].target_vmaf == 92
    assert profiles["iphone_video"].video_bitrate_bps == 30_000


def test_get_profile_raises_for_unknown() -> None:
    with pytest.raises(KeyError, match="Unknown profile"):
        get_profile("nonexistent_profile", user_config={})


def test_parse_process_priority() -> None:
    assert parse_process_priority(None) == ProcessPriority.IDLE
    assert parse_process_priority("") == ProcessPriority.IDLE
    assert parse_process_priority("BELOW_NORMAL") == ProcessPriority.BELOW_NORMAL
    assert parse_process_priority(ProcessPriority.HIGH) == ProcessPriority.HIGH
    assert parse_process_priority("invalid_value") == ProcessPriority.IDLE
