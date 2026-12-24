"""Common configuration settings and user config loading for Smart Encoder."""

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml
from loguru import logger

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
USER_CONFIG_PATH = PROJECT_ROOT / "config.user.yaml"
DEFAULT_PROFILES_PATH = PROJECT_ROOT / "profiles.yaml"


def load_user_config(config_path: Path = USER_CONFIG_PATH) -> dict[str, Any]:
    """Load optional local overrides from `config.user.yaml`."""
    if not config_path.is_file():
        logger.debug(f"User config '{config_path}' not found. Relying on defaults and PATH.")
        return {}
    try:
        raw = config_path.read_text(encoding="utf-8")
        parsed = yaml.safe_load(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception as exc:
        logger.warning(f"Could not load or parse '{config_path}': {exc}")
        return {}


class ProcessPriority(StrEnum):
    """OS scheduling priority for encoding subprocesses."""

    IDLE = "idle"
    BELOW_NORMAL = "below_normal"
    NORMAL = "normal"
    ABOVE_NORMAL = "above_normal"
    HIGH = "high"


def parse_process_priority(
    value: Any,
    default: ProcessPriority = ProcessPriority.IDLE,
) -> ProcessPriority:
    """Parse a priority string into `ProcessPriority`, falling back on invalid values."""
    if isinstance(value, ProcessPriority):
        return value
    if value is None or str(value).strip() == "":
        return default
    try:
        return ProcessPriority(str(value).strip().lower())
    except ValueError:
        valid = ", ".join(p.value for p in ProcessPriority)
        logger.warning(
            f"Invalid process priority '{value}'. Expected one of: {valid}. Using '{default.value}'."
        )
        return default


USER_CONFIG: dict[str, Any] = load_user_config()
_paths_config: dict[str, Any] = USER_CONFIG.get("paths") or {}
_encoding_config: dict[str, Any] = USER_CONFIG.get("encoding") or {}

MODULE_PATH: Path | None = (
    Path(_paths_config["ffmpeg_dir"]) if _paths_config.get("ffmpeg_dir") else None
)
MODULE_UPDATE_PATH: Path | None = (
    Path(_paths_config["module_update_dir"]) if _paths_config.get("module_update_dir") else None
)
DEFAULT_PROCESS_PRIORITY: ProcessPriority = parse_process_priority(
    _encoding_config.get("priority"),
    default=ProcessPriority.IDLE,
)

# --- Logging Configuration ---
LOGGER_FORMAT = (
    "<green>{time:MM-DD HH:mm:ss}</green> | "
    "<level>{level: <8}</level> | "
    "<cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> | "
    "{process} - <level>{message}</level>"
)
SUCCESS_LOG_RANDOM_LENGTH = 10

# --- Relative Directory and File Names (resolved against project_dir at runtime) ---
ERROR_DIR_NAME = "encode_error"
SKIPPED_DIR_NAME = "skipped_dir"
LOAD_FAILED_DIR_NAME = "load_failed"
LOAD_FAILED_LOG_NAME = "list.txt"
NO_AUDIO_ERROR_DIR_NAME = "no_audio_found"
NO_DURATION_ERROR_DIR_NAME = "no_duration_found"
OVERSIZED_ERROR_DIR_NAME = "oversized_unfixable"

COMPLETED_LOG_FILE_NAME = "combined_log.yaml"
DEFAULT_SUCCESS_LOG_YAML = "success_log.yaml"
COMMAND_TEXT = "cmd.txt"

MINIMUM_FILE_SIZE = 100_000
MAX_ENCODE_RETRIES = 9
FLAC_TO_OPUS_BPS = 510_000

# Intentionally excludes "und" so undetermined audio streams trigger Whisper detection.
LANGUAGE_WORDS: frozenset[str] = frozenset(
    {
        "ja",
        "jp",
        "en",
        "zh",
        "zh-cn",
        "zh-tw",
        "chinese",
        "jpn",
        "eng",
        "zho",
        "chi",
        "japanese",
        "jap",
    }
)


class JobStatus(StrEnum):
    """Persistent state machine values for `EncodeInfo`."""

    PENDING = "pending"
    PREPROCESSING_STARTED = "preprocessing_started"
    CRF_SEARCH_STARTED = "crf_search_started"
    PREPROCESSING_DONE = "preprocessing_done"
    ENCODING_FFMPEG_STARTED = "encoding_ffmpeg_started"
    COMPLETED = "completed"
    ERROR_RETRYABLE = "error_retryable"
    ERROR_PERMANENT = "error_permanent"
    SKIPPED = "skipped"


@dataclass(frozen=True, slots=True)
class ErrorDirs:
    """Resolved error directory layout for a specific target `project_dir`."""

    base: Path
    skipped: Path
    load_failed: Path
    load_failed_log: Path
    no_audio: Path
    no_duration: Path
    oversized: Path


def get_error_dirs(project_dir: Path) -> ErrorDirs:
    """Resolve error directory paths relative to `project_dir`."""
    base = project_dir.resolve() / ERROR_DIR_NAME
    load_failed = base / LOAD_FAILED_DIR_NAME
    return ErrorDirs(
        base=base,
        skipped=base / SKIPPED_DIR_NAME,
        load_failed=load_failed,
        load_failed_log=load_failed / LOAD_FAILED_LOG_NAME,
        no_audio=base / NO_AUDIO_ERROR_DIR_NAME,
        no_duration=base / NO_DURATION_ERROR_DIR_NAME,
        oversized=base / OVERSIZED_ERROR_DIR_NAME,
    )
