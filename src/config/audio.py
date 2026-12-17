"""Audio configuration constants for Smart Encoder."""

_BASE_AUDIO_EXTENSIONS = (".flac", ".wav", ".mp3", ".opus", ".m4a", ".m4b")
# Include `.!qb` because completed qBittorrent files occasionally retain the suffix.
_QB_AUDIO_EXTENSIONS = tuple(f"{ext}.!qb" for ext in _BASE_AUDIO_EXTENSIONS)
AUDIO_EXTENSIONS = _BASE_AUDIO_EXTENSIONS + _QB_AUDIO_EXTENSIONS

DEFAULT_AUDIO_ENCODER = "libopus"
TARGET_BIT_RATE_IPHONE_XR = 50_000

# Relative directory names (resolved dynamically against project_dir).
AUDIO_ENCODED_ROOT_DIR_NAME = (
    f"Encoded_{DEFAULT_AUDIO_ENCODER}_{TARGET_BIT_RATE_IPHONE_XR // 1000}kbps"
)
AUDIO_ENCODED_RAW_DIR_NAME = f"{AUDIO_ENCODED_ROOT_DIR_NAME}_raw"

AUDIO_COMMENT_ENCODED = "encoded_by_Kerasty"
