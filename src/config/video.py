"""Video configuration constants and YAML-driven encoding profiles."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from loguru import logger

from .common import (
    DEFAULT_PROFILES_PATH,
    ERROR_DIR_NAME,
    SKIPPED_DIR_NAME,
    USER_CONFIG,
)

# --- General Video Settings ---
DEFAULT_MAX_WORKERS = 4
VIDEO_BITRATE_LOW_THRESHOLD = 100_000

_BASE_VIDEO_EXTENSIONS = (
    ".wmv",
    ".ts",
    ".mp4",
    ".mov",
    ".mpg",
    ".mkv",
    ".avi",
    ".iso",
    ".m2ts",
    ".rmvb",
    ".3gp",
    ".flv",
    ".vob",
    ".webm",
    ".m4v",
    ".asf",
    ".mts",
)
# Include `.!qb` because completed qBittorrent files occasionally retain the suffix.
_QB_VIDEO_EXTENSIONS = tuple(f"{ext}.!qb" for ext in _BASE_VIDEO_EXTENSIONS)
VIDEO_EXTENSIONS = _BASE_VIDEO_EXTENSIONS + _QB_VIDEO_EXTENSIONS

EXCEPT_FORMAT: frozenset[str] = frozenset({"av1"})
ENCODERS: tuple[str, ...] = ("libsvtav1",)
encoders_str = "_".join(ENCODERS)

HEVC_ENCODER = "hevc_nvenc"
AV1_ENCODER = "libsvtav1"
OPUS_ENCODER = "libopus"
SKIP_VIDEO_CODEC_NAMES: frozenset[str] = frozenset({"mjpeg"})

# Relative directory names (resolved dynamically against project_dir).
VIDEO_OUT_DIR_NAME = f"{encoders_str}_encoded"
COMPLETED_RAW_DIR_NAME = f"{VIDEO_OUT_DIR_NAME}_raw"
VIDEO_COMMENT_ENCODED = "encoded_by_Kerasty"

# --- Default Fallback Parameters ---
MANUAL_CRF = 26
MAX_CRF = 51
TARGET_VMAF = 95
TARGET_XPSNR = 42
MAX_ENCODED_PERCENT = 97
SAMPLE_EVERY = "7m"

# --- Stream Selection Settings ---
AUDIO_OPUS_CODECS: frozenset[str] = frozenset(
    {"pcm", "cook", "wmav2", "wmapro", "wma", "flac"}
)
BITMAP_SUBTITLE_CODECS: frozenset[str] = frozenset(
    {"pgs", "hdmv_pgs_subtitle", "dvd_subtitle", "vobsub", "dvb_subtitle"}
)
TEXT_SUBTITLE_CODECS: frozenset[str] = frozenset(
    {"subrip", "srt", "ass", "ssa", "webvtt"}
)
MP4_NATIVE_SUBTITLE_CODECS: frozenset[str] = frozenset({"mov_text", "tx3g"})
SUBTITLE_MKV_CODECS: frozenset[str] = (
    BITMAP_SUBTITLE_CODECS | TEXT_SUBTITLE_CODECS | MP4_NATIVE_SUBTITLE_CODECS
)

# --- iPhone XR Defaults (fixed unit: bps, not kbps) ---
MANUAL_VIDEO_BIT_RATE_IPHONE_XR = 30_000
MANUAL_AUDIO_BIT_RATE_IPHONE_XR = 50_000
MANUAL_FPS_IPHONE_XR = 20
IPHONE_XR_VIDEO_FILTER = "scale=-1:414"
VIDEO_CODEC_IPHONE_XR = "libsvtav1"
AUDIO_CODEC_IPHONE_XR = "libopus"
OUTPUT_DIR_IPHONE_NAME = (
    f"converted_{VIDEO_CODEC_IPHONE_XR}_"
    f"vbitrate_{MANUAL_VIDEO_BIT_RATE_IPHONE_XR // 1000}k_"
    f"abitrate_{MANUAL_AUDIO_BIT_RATE_IPHONE_XR // 1000}k"
)

EXCEPT_FOLDERS_KEYWORDS: tuple[str, ...] = (
    VIDEO_OUT_DIR_NAME,
    COMPLETED_RAW_DIR_NAME,
    SKIPPED_DIR_NAME,
    ERROR_DIR_NAME,
    "converted",
    "encoded",
    ".ab-av1-",
    "checked",
    "_raw",
    "TARGET_VMAF_HIGH",
)


@dataclass(frozen=True, slots=True)
class EncodingProfile:
    """Unified encoding configuration passed identically to `ab-av1` and FFmpeg."""

    name: str
    encoder: str = AV1_ENCODER
    preset: int = 5
    pix_fmt: str = "yuv420p10le"
    manual_crf: float = MANUAL_CRF
    max_crf: float = MAX_CRF
    target_vmaf: int = TARGET_VMAF
    target_xpsnr: float = TARGET_XPSNR
    max_encoded_percent: int = MAX_ENCODED_PERCENT
    sample_every: str = SAMPLE_EVERY
    keyint_sec: int = 10
    lp: int = 0
    fps_mode: str = "passthrough"
    svtav1_params: dict[str, int | str] = field(
        default_factory=lambda: {"tune": 0, "enable-overlays": 1, "scd": 1}
    )
    # Fixed-bitrate mobile / audio profiles
    video_bitrate_bps: int = MANUAL_VIDEO_BIT_RATE_IPHONE_XR
    audio_codec: str = AUDIO_CODEC_IPHONE_XR
    audio_bitrate_bps: int = MANUAL_AUDIO_BIT_RATE_IPHONE_XR
    video_filter: str = ""
    fps: int | None = None
    output_dir_name: str = ""


def _builtin_profiles() -> dict[str, EncodingProfile]:
    """Provide built-in fallback profiles when `profiles.yaml` is absent."""
    return {
        "default": EncodingProfile(name="default"),
        "anime": EncodingProfile(
            name="anime",
            preset=4,
            svtav1_params={
                "tune": 0,
                "enable-overlays": 1,
                "scd": 1,
                "film-grain": 0,
                "enable-variance-boost": 1,
                "variance-boost-strength": 2,
            },
        ),
        "live": EncodingProfile(
            name="live",
            preset=5,
            manual_crf=28,
            svtav1_params={
                "tune": 0,
                "enable-overlays": 1,
                "scd": 1,
                "film-grain": 8,
                "film-grain-denoise": 0,
                "enable-variance-boost": 1,
                "variance-boost-strength": 2,
            },
        ),
        "iphone_video": EncodingProfile(
            name="iphone_video",
            preset=6,
            video_bitrate_bps=MANUAL_VIDEO_BIT_RATE_IPHONE_XR,
            audio_codec=AUDIO_CODEC_IPHONE_XR,
            audio_bitrate_bps=MANUAL_AUDIO_BIT_RATE_IPHONE_XR,
            video_filter=IPHONE_XR_VIDEO_FILTER,
            fps=MANUAL_FPS_IPHONE_XR,
            output_dir_name=OUTPUT_DIR_IPHONE_NAME,
        ),
        "iphone_audio": EncodingProfile(
            name="iphone_audio",
            audio_codec=AUDIO_CODEC_IPHONE_XR,
            audio_bitrate_bps=MANUAL_AUDIO_BIT_RATE_IPHONE_XR,
            output_dir_name=f"Encoded_{AUDIO_CODEC_IPHONE_XR}_{MANUAL_AUDIO_BIT_RATE_IPHONE_XR // 1000}kbps",
        ),
    }


def _merge_profile(base: EncodingProfile, overrides: dict[str, Any]) -> EncodingProfile:
    """Apply YAML override keys onto an `EncodingProfile`."""
    merged_svt = dict(base.svtav1_params)
    if isinstance(overrides.get("svtav1_params"), dict):
        merged_svt.update(overrides["svtav1_params"])

    return EncodingProfile(
        name=base.name,
        encoder=str(overrides.get("encoder", base.encoder)),
        preset=int(overrides.get("preset", base.preset)),
        pix_fmt=str(overrides.get("pix_fmt", base.pix_fmt)),
        manual_crf=float(overrides.get("manual_crf", base.manual_crf)),
        max_crf=float(overrides.get("max_crf", base.max_crf)),
        target_vmaf=int(overrides.get("target_vmaf", base.target_vmaf)),
        target_xpsnr=float(overrides.get("target_xpsnr", base.target_xpsnr)),
        max_encoded_percent=int(overrides.get("max_encoded_percent", base.max_encoded_percent)),
        sample_every=str(overrides.get("sample_every", base.sample_every)),
        keyint_sec=int(overrides.get("keyint_sec", base.keyint_sec)),
        lp=int(overrides.get("lp", base.lp)),
        fps_mode=str(overrides.get("fps_mode", base.fps_mode)),
        svtav1_params=merged_svt,
        video_bitrate_bps=int(overrides.get("video_bitrate_bps", base.video_bitrate_bps)),
        audio_codec=str(overrides.get("audio_codec", base.audio_codec)),
        audio_bitrate_bps=int(overrides.get("audio_bitrate_bps", base.audio_bitrate_bps)),
        video_filter=str(overrides.get("video_filter", base.video_filter)),
        fps=int(overrides["fps"]) if overrides.get("fps") is not None else base.fps,
        output_dir_name=str(overrides.get("output_dir_name", base.output_dir_name)),
    )


def load_profiles(
    profiles_path: Path = DEFAULT_PROFILES_PATH,
    user_config: dict[str, Any] | None = None,
) -> dict[str, EncodingProfile]:
    """Load profiles from `profiles.yaml` and merge overrides from `config.user.yaml`."""
    profiles = _builtin_profiles()

    if profiles_path.is_file():
        try:
            raw = yaml.safe_load(profiles_path.read_text(encoding="utf-8"))
            yaml_profiles = raw.get("profiles", {}) if isinstance(raw, dict) else {}
            for name, cfg in yaml_profiles.items():
                if not isinstance(cfg, dict):
                    continue
                base = profiles.get(name, EncodingProfile(name=name))
                profiles[name] = _merge_profile(base, cfg)
        except Exception as exc:
            logger.warning(f"Failed to load profiles from '{profiles_path}': {exc}. Using defaults.")

    effective_user_config = USER_CONFIG if user_config is None else user_config
    user_profiles = (
        effective_user_config.get("profiles", {})
        if isinstance(effective_user_config, dict)
        else {}
    )
    if isinstance(user_profiles, dict):
        for name, cfg in user_profiles.items():
            if not isinstance(cfg, dict):
                continue
            base = profiles.get(name, EncodingProfile(name=name))
            profiles[name] = _merge_profile(base, cfg)

    return profiles


def get_profile(name: str = "default", user_config: dict[str, Any] | None = None) -> EncodingProfile:
    """Retrieve a named encoding profile, raising `KeyError` if unknown."""
    profiles = load_profiles(user_config=user_config)
    if name not in profiles:
        available = ", ".join(sorted(profiles))
        raise KeyError(f"Unknown profile '{name}'. Available profiles: {available}")
    return profiles[name]
