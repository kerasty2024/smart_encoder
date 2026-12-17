"""Media file discovery, `.!qb` cleanup, normalization, and archival helpers."""

import re
import shutil
from pathlib import Path
from typing import Any

import yaml
from loguru import logger

from ..config.audio import AUDIO_EXTENSIONS
from ..config.common import DEFAULT_SUCCESS_LOG_YAML, ERROR_DIR_NAME, MINIMUM_FILE_SIZE
from ..config.video import EXCEPT_FOLDERS_KEYWORDS, VIDEO_EXTENSIONS
from ..utils.format_utils import formatted_size
from ..utils.io_utils import has_qb_marker, strip_qb_from_name

_KOREAN_PATTERN = re.compile(
    r"[\uac00-\ud7af\u1100-\u11ff\u3130-\u318f\ua960-\ua97f\ud7b0-\ud7ff]+"
)


def _base_extensions(extensions: tuple[str, ...]) -> tuple[str, ...]:
    """Return lowercased base extensions without `.!qb` duplicates."""
    return tuple(
        sorted({ext.lower() for ext in extensions if not ext.lower().endswith(".!qb")})
    )


def _matches_media_extension(path: Path, base_exts: tuple[str, ...]) -> bool:
    """Match media files case-insensitively even when `.!qb` appears in the name."""
    cleaned = strip_qb_from_name(path.name).lower()
    return any(cleaned.endswith(ext) for ext in base_exts)


class ProcessFiles:
    """Discover and maintain media files under a target directory."""

    def __init__(self, path: Path, args: Any | None = None):
        self.args = args
        self.dirs: set[Path] = set()
        self.files: tuple[Path, ...] = ()
        self.source_dir: Path | None = self._get_source_directory_from_path(path)

        if self.source_dir is None:
            logger.warning(f"No valid source file/directory found for path: {path}.")
            return

        self.set_dirs_to_scan()
        self.set_files_to_process()

        # Always strip `.!qb` markers (even when --not-rename is set) so completed
        # qBittorrent moves with lingering `.!qb` suffixes encode cleanly.
        if self.files:
            self.strip_qb_from_discovered_files()

        if not getattr(self.args, "not_rename", False) and self.files:
            logger.debug("Standardizing discovered file names.")
            self.standardize_discovered_file_names()

    @staticmethod
    def _get_source_directory_from_path(input_path: Path | None) -> Path | None:
        if input_path is None:
            return None
        resolved = input_path.resolve()
        if not resolved.exists():
            logger.error(f"Input path does not exist: {resolved}")
            return None
        if resolved.is_file():
            return resolved.parent
        if resolved.is_dir():
            return resolved
        logger.warning(f"Input path {resolved} is neither a file nor a directory.")
        return None

    def set_files_to_process(self) -> None:
        raise NotImplementedError("Subclasses must implement set_files_to_process().")

    def set_dirs_to_scan(self) -> None:
        if not self.source_dir:
            self.dirs = set()
            return

        def is_excluded(candidate: Path) -> bool:
            posix_lower = candidate.as_posix().lower()
            return any(kw.lower() in posix_lower for kw in EXCEPT_FOLDERS_KEYWORDS)

        manual_mode = bool(self.args and getattr(self.args, "manual_mode", False))
        discovered: set[Path] = set()
        if manual_mode or not is_excluded(self.source_dir):
            discovered.add(self.source_dir)

        for entry in self.source_dir.rglob("*"):
            if entry.is_dir() and (manual_mode or not is_excluded(entry)):
                discovered.add(entry.resolve())

        self.dirs = discovered
        logger.debug(f"Set {len(self.dirs)} directories to scan under {self.source_dir}")

    def strip_qb_from_discovered_files(self) -> None:
        """Remove `.!qb` from filenames before probing/encoding, guarding collisions and locks."""
        updated: list[Path] = []
        for file_path in self.files:
            if not has_qb_marker(file_path.name):
                updated.append(file_path)
                continue
            if not file_path.exists():
                logger.warning(f"File vanished before `.!qb` cleanup: {file_path}")
                continue

            cleaned_name = strip_qb_from_name(file_path.name)
            if cleaned_name == file_path.name:
                updated.append(file_path)
                continue

            target_path = file_path.with_name(cleaned_name)
            if target_path.exists():
                logger.warning(
                    f"Cannot strip `.!qb` from '{file_path.name}': '{cleaned_name}' already exists. Keeping original name."
                )
                updated.append(file_path)
                continue

            try:
                file_path.rename(target_path)
                logger.info(f"Stripped `.!qb`: '{file_path.name}' -> '{target_path.name}'")
                updated.append(target_path)
            except PermissionError as exc:
                logger.warning(
                    f"Skipping locked `.!qb` file (likely still downloading): {file_path.name} ({exc})"
                )
            except OSError as exc:
                logger.error(f"Failed removing `.!qb` from '{file_path.name}': {exc}")
                updated.append(file_path)

        self.files = tuple(updated)

    def remove_empty_dirs(self) -> None:
        if not self.source_dir:
            return
        deleted = True
        while deleted:
            deleted = False
            all_dirs = sorted(
                (d for d in self.source_dir.rglob("*") if d.is_dir()),
                reverse=True,
            )
            for candidate in all_dirs:
                if not candidate.exists():
                    continue
                if not any(candidate.iterdir()):
                    try:
                        candidate.rmdir()
                        deleted = True
                    except FileNotFoundError:
                        continue
                    except OSError as exc:
                        logger.error(f"Cannot delete empty directory {candidate}: {exc}")

    def delete_temp_folders(self) -> None:
        if not self.source_dir:
            return
        temp_dirs: list[Path] = []
        for pattern in (".ab-av1-*", ".temp*"):
            temp_dirs.extend(self.source_dir.rglob(pattern))
        for temp_dir in temp_dirs:
            if temp_dir.is_dir():
                try:
                    shutil.rmtree(temp_dir)
                    logger.info(f"Deleted temporary folder: {temp_dir}")
                except OSError as exc:
                    logger.error(f"Failed deleting temporary folder {temp_dir}: {exc}")
        self.set_dirs_to_scan()

    def move_raw_folder_if_no_process_files(self, destination_root: Path) -> None:
        if not self.source_dir:
            return
        dest_root = destination_root.resolve()
        for sub_dir in self.dirs - {self.source_dir}:
            if not sub_dir.is_dir():
                continue
            checker = self.__class__(sub_dir, self.args)
            if checker.files:
                continue
            try:
                rel = sub_dir.relative_to(self.source_dir)
            except ValueError:
                continue
            target = dest_root / rel
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.exists():
                    if target.is_dir():
                        shutil.rmtree(target)
                    else:
                        continue
                sub_dir.rename(target)
                logger.debug(f"Moved empty raw directory {sub_dir} -> {target}")
            except OSError as exc:
                logger.error(f"Error moving directory {sub_dir} -> {target}: {exc}")
        self.set_dirs_to_scan()
        self.set_files_to_process()

    def standardize_discovered_file_names(self) -> None:
        """Collapse whitespace and remove Hangul characters from filenames."""
        if not self.files:
            return
        updated: list[Path] = list(self.files)
        for i, file_path in enumerate(self.files):
            if not file_path.exists():
                continue
            stem = re.sub(r"\s+", " ", file_path.stem).strip()
            stem = _KOREAN_PATTERN.sub("", stem)
            new_name = stem + file_path.suffix
            if new_name == file_path.name:
                continue
            target = file_path.with_name(new_name)
            if target.exists():
                logger.warning(f"Cannot rename '{file_path.name}' -> '{new_name}': target exists.")
                continue
            try:
                file_path.rename(target)
                logger.info(f"Renamed '{file_path.name}' -> '{new_name}'")
                updated[i] = target
            except OSError as exc:
                logger.error(f"Error renaming '{file_path.name}' -> '{new_name}': {exc}")
        self.files = tuple(updated)

    def remove_small_files(self, min_size_bytes: int = MINIMUM_FILE_SIZE) -> None:
        if not self.files:
            return
        surviving: list[Path] = []
        for file_path in self.files:
            if not file_path.exists():
                continue
            try:
                size = file_path.stat().st_size
                if size < min_size_bytes:
                    file_path.unlink(missing_ok=True)
                    logger.info(f"Deleted small file: {file_path.name} ({formatted_size(size)})")
                else:
                    surviving.append(file_path)
            except OSError as exc:
                logger.error(f"Error checking/deleting small file {file_path.name}: {exc}")
                surviving.append(file_path)
        self.files = tuple(surviving)


class ProcessVideoFiles(ProcessFiles):
    """Discover video files case-insensitively (including `.!qb` variants)."""

    def set_files_to_process(self) -> None:
        if not self.dirs:
            self.files = ()
            return
        base_exts = _base_extensions(VIDEO_EXTENSIONS)
        discovered: set[Path] = set()
        for directory in self.dirs:
            if not directory.is_dir():
                continue
            for entry in directory.iterdir():
                if entry.is_file() and _matches_media_extension(entry, base_exts):
                    discovered.add(entry)
        self.files = tuple(sorted(discovered))
        logger.debug(f"ProcessVideoFiles: discovered {len(self.files)} video files.")


class ProcessPhoneFiles(ProcessVideoFiles):
    """Discover video files excluding stems already recorded in `success_log.yaml`."""

    def set_files_to_process(self) -> None:
        super().set_files_to_process()
        if not self.source_dir:
            return
        success_log_path = self.source_dir / DEFAULT_SUCCESS_LOG_YAML
        processed_stems: set[str] = set()
        if success_log_path.is_file():
            try:
                loaded = yaml.safe_load(success_log_path.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    processed_stems = {
                        Path(entry["input_file"]).stem
                        for entry in loaded
                        if isinstance(entry, dict) and "input_file" in entry
                    }
            except Exception as exc:
                logger.error(f"Error reading success log {success_log_path}: {exc}")

        if processed_stems:
            before = len(self.files)
            self.files = tuple(
                f for f in self.files if Path(strip_qb_from_name(f.name)).stem not in processed_stems
            )
            logger.info(
                f"ProcessPhoneFiles: excluded {before - len(self.files)} already-processed files."
            )


class ProcessAudioFiles(ProcessFiles):
    """Discover audio files case-insensitively (including `.!qb` variants)."""

    def set_files_to_process(self) -> None:
        if not self.dirs:
            self.files = ()
            return
        base_exts = _base_extensions(AUDIO_EXTENSIONS)
        discovered: set[Path] = set()
        for directory in self.dirs:
            if not directory.is_dir():
                continue
            for entry in directory.iterdir():
                if entry.is_file() and _matches_media_extension(entry, base_exts):
                    discovered.add(entry)
        self.files = tuple(sorted(discovered))
        logger.debug(f"ProcessAudioFiles: discovered {len(self.files)} audio files.")


def cleanup_empty_error_dirs(base_path: Path) -> None:
    """Remove error subdirectories that no longer hold any media files."""
    error_dir = base_path.resolve() / ERROR_DIR_NAME
    if not error_dir.is_dir():
        return

    media_exts = _base_extensions(VIDEO_EXTENSIONS + AUDIO_EXTENSIONS)
    for sub_dir in [d for d in error_dir.iterdir() if d.is_dir()]:
        has_media = any(
            entry.is_file() and _matches_media_extension(entry, media_exts)
            for entry in sub_dir.rglob("*")
        )
        if not has_media:
            try:
                shutil.rmtree(sub_dir)
                logger.info(f"Removed empty error directory: {sub_dir}")
            except OSError as exc:
                logger.error(f"Failed removing error directory {sub_dir}: {exc}")

    try:
        if not any(error_dir.iterdir()):
            error_dir.rmdir()
    except OSError:
        pass
