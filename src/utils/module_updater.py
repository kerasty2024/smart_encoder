"""External executable resolution, verification, and optional auto-updating."""

import shutil
import subprocess
import sys

from loguru import logger

from ..config.common import MODULE_PATH, MODULE_UPDATE_PATH


class Modules:
    """Resolve and verify external CLI tools (`ffmpeg`, `ffprobe`, `ab-av1`)."""

    @staticmethod
    def update() -> None:
        """Move staged tool updates from `module_update_dir` into `ffmpeg_dir`."""
        if not MODULE_UPDATE_PATH:
            logger.debug("`module_update_dir` not configured. Skipping module update check.")
            return
        if not MODULE_PATH:
            logger.error(
                f"Cannot update modules: `module_update_dir` is '{MODULE_UPDATE_PATH}', "
                "but `ffmpeg_dir` is not configured."
            )
            return
        if not MODULE_UPDATE_PATH.is_dir():
            logger.warning(
                f"Configured module update directory '{MODULE_UPDATE_PATH}' does not exist. Skipping."
            )
            return

        logger.info(f"Checking for module updates from '{MODULE_UPDATE_PATH}' to '{MODULE_PATH}'...")
        items = list(MODULE_UPDATE_PATH.iterdir())
        if not items:
            logger.info("No files found in module update directory.")
            return

        MODULE_PATH.mkdir(parents=True, exist_ok=True)
        for item in items:
            dest = MODULE_PATH / item.name
            try:
                if dest.is_dir() and item.is_dir():
                    shutil.rmtree(dest)
                shutil.move(str(item), str(dest))
                logger.info(f"Updated module '{item.name}' -> '{dest}'")
            except Exception as exc:
                logger.error(f"Failed to move '{item.name}' to '{dest}': {exc}")

    @staticmethod
    def resolve_executable(name: str) -> str:
        """Resolve an executable from `config.user.yaml` `ffmpeg_dir`, then PATH."""
        exe_name = f"{name}.exe" if sys.platform == "win32" and not name.lower().endswith(".exe") else name
        if MODULE_PATH and MODULE_PATH.is_dir():
            candidate = MODULE_PATH / exe_name
            if candidate.is_file():
                return str(candidate)
        found = shutil.which(name)
        return found if found else name

    @staticmethod
    def _verify_tool(name: str, version_arg: str = "-version", *, required: bool = True) -> bool:
        """Execute a tool version command and log its first line."""
        exe = Modules.resolve_executable(name)
        try:
            result = subprocess.run(
                [exe, version_arg],
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
            )
            first_line = next((line for line in result.stdout.splitlines() if line.strip()), "unknown")
            logger.info(f"{name} check OK ({exe}): {first_line}")
            return True
        except FileNotFoundError:
            log_fn = logger.error if required else logger.warning
            log_fn(
                f"'{name}' executable not found. Add it to PATH or set `paths.ffmpeg_dir` in config.user.yaml."
            )
            return False
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            log_fn = logger.error if required else logger.warning
            log_fn(f"{name} version check failed: {exc}")
            return False

    @staticmethod
    def verify_ffmpeg() -> bool:
        """Verify that `ffmpeg` and `ffprobe` are runnable."""
        ffmpeg_ok = Modules._verify_tool("ffmpeg", "-version", required=True)
        ffprobe_ok = Modules._verify_tool("ffprobe", "-version", required=True)
        return ffmpeg_ok and ffprobe_ok

    @staticmethod
    def verify_ab_av1(*, required: bool = False) -> bool:
        """Verify that `ab-av1` is runnable."""
        return Modules._verify_tool("ab-av1", "--version", required=required)

    @staticmethod
    def run_all(*, check_ab_av1: bool = True) -> None:
        """Run module update and executable health checks."""
        Modules.update()
        Modules.verify_ffmpeg()
        if check_ab_av1:
            Modules.verify_ab_av1(required=False)
