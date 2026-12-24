"""Main entry point for Smart Encoder."""

import os
import sys
from pathlib import Path

from loguru import logger

from src.cli import get_args
from src.config.common import LOGGER_FORMAT
from src.pipeline.video_pipeline import (
    PhoneEncodingPipeline,
    StandardVideoPipeline,
)
from src.utils.ffmpeg_utils import set_subprocess_priority
from src.utils.module_updater import Modules

logger.remove()
logger.add(sys.stderr, level="DEBUG" if __debug__ else "INFO", format=LOGGER_FORMAT)


def main(argv: list[str] | None = None) -> None:
    """Parse arguments, verify external tools, and run the selected pipeline."""
    args = get_args(argv)

    logger.remove()
    logger.add(sys.stderr, level=args.log_level, format=LOGGER_FORMAT)
    logger.debug(f"Parsed arguments: {args}")

    set_subprocess_priority(args.priority)
    logger.info(f"Encoding subprocess priority: {args.priority}")

    is_phone = bool(args.iphone_specific_task or args.debug_iphone_mode)
    needs_ab_av1 = not (is_phone or args.audio_only or args.manual_mode)
    Modules.run_all(check_ab_av1=needs_ab_av1)

    project_path = Path(args.target_dir).resolve() if args.target_dir else Path.cwd().resolve()
    logger.info(f"Target directory: {project_path}")

    if args.debug_iphone_mode:
        args.processes = 1
        args.audio_only = True
        args.move_raw_file = True
        logger.info("Running PhoneEncodingPipeline in debug-iphone mode.")
        phone_pipeline = PhoneEncodingPipeline(project_path, args=args)
        phone_pipeline.process_multi_file()
        phone_pipeline.post_actions()
    elif args.iphone_specific_task:
        logger.info("Running PhoneEncodingPipeline.")
        phone_pipeline = PhoneEncodingPipeline(project_path, args=args)
        phone_pipeline.process_multi_file()
        phone_pipeline.post_actions()
    else:
        logger.info(f"Running StandardVideoPipeline (profile={args.profile}).")
        standard_pipeline = StandardVideoPipeline(project_path, args=args)
        standard_pipeline.run()

    logger.success("Smart Encoder process finished.")


if __name__ == "__main__":
    # Avoid MKL duplicate OpenMP runtime aborts when faster-whisper/CTranslate2 loads on Windows.
    os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "True")
    main()
