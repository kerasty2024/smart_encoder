"""Command-line interface argument parser for Smart Encoder."""

import argparse
from pathlib import Path

from loguru import logger

from .config.common import DEFAULT_PROCESS_PRIORITY, ProcessPriority
from .config.video import load_profiles


def get_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse and validate CLI arguments for Smart Encoder."""
    available_profiles = sorted(load_profiles())
    parser = argparse.ArgumentParser(description="Smart Encoder for video and audio files.")
    parser.add_argument("--processes", type=int, default=4, help="Number of worker processes.")
    parser.add_argument("--random", action="store_true", help="Encode files in random order.")
    parser.add_argument(
        "--not-rename",
        action="store_true",
        help="Skip filename standardization (`.!qb` markers are still stripped).",
    )
    parser.add_argument(
        "--audio-only",
        action="store_true",
        help="Process only audio files (iPhone pipeline).",
    )
    parser.add_argument(
        "--move-raw-file",
        action="store_true",
        help="Archive original files after verified encoding.",
    )
    parser.add_argument(
        "--manual-mode",
        action="store_true",
        help="Skip ab-av1 CRF search and use profile manual CRF.",
    )
    parser.add_argument(
        "--av1-only",
        action="store_true",
        help="Kept for CLI compatibility (libsvtav1 is the default encoder).",
    )
    parser.add_argument(
        "--keep-mtime",
        action="store_true",
        help="Preserve original modification time on output files.",
    )
    parser.add_argument(
        "--log-level",
        type=str,
        default="INFO",
        choices=["TRACE", "DEBUG", "INFO", "WARNING", "ERROR"],
        help="Logging verbosity level.",
    )
    parser.add_argument(
        "--allow-no-audio",
        action="store_true",
        help="Encode video even when no suitable audio stream is found.",
    )
    parser.add_argument(
        "--temp-work-dir",
        type=str,
        default=None,
        help="Directory for temporary analysis files (e.g., a RAM disk).",
    )
    parser.add_argument(
        "--iphone-specific-task",
        action="store_true",
        help="Run the mobile-optimized PhoneEncodingPipeline.",
    )
    parser.add_argument(
        "--debug-iphone-mode",
        action="store_true",
        help="Run PhoneEncodingPipeline with single-process audio-only defaults.",
    )
    parser.add_argument(
        "--target-dir",
        type=str,
        default=None,
        help="Target media directory (defaults to current working directory).",
    )
    parser.add_argument(
        "--profile",
        type=str,
        default="default",
        help=f"Encoding profile from profiles.yaml/config.user.yaml (available: {', '.join(available_profiles)}).",
    )
    parser.add_argument(
        "--preset",
        type=int,
        default=None,
        help="Override encoder preset for both ab-av1 and FFmpeg.",
    )
    parser.add_argument(
        "--lp",
        type=int,
        default=None,
        help="Override SVT-AV1 level of parallelism (`lp`, range 0-6).",
    )
    parser.add_argument(
        "--vmaf",
        type=int,
        default=None,
        help="Override target VMAF score for ab-av1 CRF search.",
    )
    parser.add_argument(
        "--xpsnr",
        action="store_true",
        help="Use ab-av1 `--min-xpsnr` instead of `--min-vmaf` when supported.",
    )
    parser.add_argument(
        "--priority",
        type=str,
        default=DEFAULT_PROCESS_PRIORITY.value,
        choices=[p.value for p in ProcessPriority],
        help=(
            "OS process priority for encoding subprocesses "
            f"(default: {DEFAULT_PROCESS_PRIORITY.value})."
        ),
    )

    args = parser.parse_args(argv)

    if args.profile not in available_profiles:
        parser.error(
            f"Unknown profile '{args.profile}'. Available profiles: {', '.join(available_profiles)}"
        )

    if args.temp_work_dir:
        temp_dir_path = Path(args.temp_work_dir)
        if not temp_dir_path.is_dir():
            try:
                temp_dir_path.mkdir(parents=True, exist_ok=True)
                logger.info(f"Created temporary working directory: {temp_dir_path}")
            except OSError as exc:
                parser.error(
                    f"Invalid --temp-work-dir '{args.temp_work_dir}': could not create directory ({exc})."
                )
        args.temp_work_dir = temp_dir_path.resolve()

    return args
