"""FFmpeg/ffprobe wrappers, `ab-av1` v0.12 helpers, and cached Whisper language detection."""

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
from collections import Counter
from contextlib import nullcontext, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from loguru import logger

from ..config.common import ProcessPriority
from ..config.video import EncodingProfile
from ..domain.exceptions import CRFSearchFailedException
from ..services.logging_service import ErrorLog
from .io_utils import append_text_locked, format_cmd_for_log, safe_int
from .module_updater import Modules

_RESOLVED_TOOL_NAMES = frozenset({"ffmpeg", "ffprobe", "ab-av1"})

_WINDOWS_PRIORITY_FLAGS: dict[ProcessPriority, str] = {
    ProcessPriority.IDLE: "IDLE_PRIORITY_CLASS",
    ProcessPriority.BELOW_NORMAL: "BELOW_NORMAL_PRIORITY_CLASS",
    ProcessPriority.NORMAL: "NORMAL_PRIORITY_CLASS",
    ProcessPriority.ABOVE_NORMAL: "ABOVE_NORMAL_PRIORITY_CLASS",
    ProcessPriority.HIGH: "HIGH_PRIORITY_CLASS",
}

_POSIX_NICE_VALUES: dict[ProcessPriority, int] = {
    ProcessPriority.IDLE: 19,
    ProcessPriority.BELOW_NORMAL: 10,
    ProcessPriority.NORMAL: 0,
    ProcessPriority.ABOVE_NORMAL: -5,
    ProcessPriority.HIGH: -10,
}

_subprocess_priority: ProcessPriority = ProcessPriority.IDLE


def set_subprocess_priority(priority: ProcessPriority | str) -> ProcessPriority:
    """Set the OS scheduling priority applied to subprocesses launched by `run_cmd`."""
    global _subprocess_priority
    _subprocess_priority = (
        priority
        if isinstance(priority, ProcessPriority)
        else ProcessPriority(str(priority).strip().lower())
    )
    return _subprocess_priority


def get_subprocess_priority() -> ProcessPriority:
    """Return the currently configured subprocess scheduling priority."""
    return _subprocess_priority


def _build_priority_popen_kwargs(priority: ProcessPriority) -> dict[str, Any]:
    """Return platform-specific `subprocess.Popen` kwargs for the given priority."""
    if sys.platform == "win32":
        flag_name = _WINDOWS_PRIORITY_FLAGS[priority]
        flag = getattr(subprocess, flag_name, 0)
        return {"creationflags": flag} if flag else {}

    nice_value = _POSIX_NICE_VALUES[priority]
    if nice_value == 0:
        return {}

    def _apply_nice() -> None:
        with suppress(OSError):
            os.nice(nice_value)

    return {"preexec_fn": _apply_nice}


def _normalize_cmd(cmd_parts: list[str] | tuple[str, ...]) -> list[str]:
    """Resolve known tool binaries on the first argv slot using `Modules`."""
    if not cmd_parts:
        return []
    cmd_list = list(cmd_parts)
    if cmd_list[0].lower() in _RESOLVED_TOOL_NAMES:
        cmd_list[0] = Modules.resolve_executable(cmd_list[0])
    return cmd_list


def run_cmd(
    cmd_parts: list[str] | tuple[str, ...],
    src_file_for_log: Path | None = None,
    error_log_dir_for_run_cmd: Path | None = None,
    show_cmd: bool = False,
    cmd_log_file_path: Path | None = None,
    timeout: float | None = None,
    priority: ProcessPriority | str | None = None,
) -> subprocess.CompletedProcess[str] | None:
    """Execute an external command safely with configurable priority and clean Ctrl+C exit."""
    cmd_list = _normalize_cmd(cmd_parts)
    if not cmd_list:
        logger.error("run_cmd received an empty command list.")
        return None

    effective_priority = (
        _subprocess_priority
        if priority is None
        else (
            priority
            if isinstance(priority, ProcessPriority)
            else ProcessPriority(str(priority).strip().lower())
        )
    )
    priority_kwargs = _build_priority_popen_kwargs(effective_priority)

    display_cmd_str = format_cmd_for_log(cmd_list)
    if show_cmd:
        logger.debug(f"Executing command: {display_cmd_str}")

    if cmd_log_file_path is not None:
        try:
            append_text_locked(cmd_log_file_path, display_cmd_str + "\n")
        except Exception as exc:
            logger.error(f"Failed to append command to {cmd_log_file_path}: {exc}")

    proc: subprocess.Popen[str] | None = None
    try:
        proc = subprocess.Popen(
            cmd_list,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
            **priority_kwargs,
        )
        stdout, stderr = proc.communicate(timeout=timeout)
        result = subprocess.CompletedProcess(
            args=cmd_list,
            returncode=proc.returncode,
            stdout=stdout,
            stderr=stderr,
        )
        if result.stdout:
            preview = result.stdout[:500] + ("..." if len(result.stdout) > 500 else "")
            logger.trace(f"Command stdout: {preview}")
        if result.stderr and result.returncode != 0:
            logger.debug(f"Command stderr (rc={result.returncode}): {result.stderr}")
        elif result.stderr:
            logger.trace(f"Command stderr (rc={result.returncode}): {result.stderr}")
        return result
    except KeyboardInterrupt:
        if proc is not None and proc.poll() is None:
            logger.warning(f"Interrupt received; terminating subprocess: {cmd_list[0]}")
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
        raise
    except FileNotFoundError:
        logger.error(
            f"Executable not found: '{cmd_list[0]}'. Check PATH or `paths.ffmpeg_dir` in config.user.yaml."
        )
        if error_log_dir_for_run_cmd and src_file_for_log:
            ErrorLog(error_log_dir_for_run_cmd).write(
                f"Command execution error for: {src_file_for_log.name}",
                f"Command: {display_cmd_str}",
                "Error: Executable not found (FileNotFoundError).",
            )
        return None
    except subprocess.TimeoutExpired:
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=3)
        logger.error(f"Command timed out after {timeout}s: {display_cmd_str}")
        if error_log_dir_for_run_cmd and src_file_for_log:
            ErrorLog(error_log_dir_for_run_cmd).write(
                f"Command execution error for: {src_file_for_log.name}",
                f"Command: {display_cmd_str}",
                f"Error: Command timed out after {timeout}s.",
            )
        return None
    except Exception as exc:
        logger.error(f"Unexpected error executing command: {exc}", exc_info=True)
        if error_log_dir_for_run_cmd and src_file_for_log:
            ErrorLog(error_log_dir_for_run_cmd).write(
                f"Command execution error for: {src_file_for_log.name}",
                f"Command: {display_cmd_str}",
                f"Exception: {type(exc).__name__} - {exc}",
            )
        return None


def ffprobe_json(media_path: Path, timeout: float = 60.0) -> dict[str, Any]:
    """Run `ffprobe` directly and return parsed JSON metadata."""
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(media_path),
    ]
    res = run_cmd(cmd, src_file_for_log=media_path, show_cmd=False, timeout=timeout)
    if res is None:
        raise RuntimeError(f"ffprobe failed to execute for {media_path}")
    if res.returncode != 0:
        raise RuntimeError(
            f"ffprobe exited with code {res.returncode} for {media_path}: {res.stderr.strip()}"
        )
    try:
        data = json.loads(res.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Invalid JSON from ffprobe for {media_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"Unexpected ffprobe JSON payload for {media_path}")
    return data


def probe_output_file(
    src_duration: float,
    out_path: Path,
    *,
    require_video: bool = True,
    require_audio: bool = False,
) -> tuple[bool, str]:
    """Verify encoded output integrity before atomic finalize and raw archival."""
    if not out_path.is_file() or out_path.stat().st_size == 0:
        return False, "Output file is missing or empty."

    try:
        data = ffprobe_json(out_path)
    except Exception as exc:
        return False, f"ffprobe verification failed: {exc}"

    streams = data.get("streams") or []
    has_video = any(s.get("codec_type") == "video" for s in streams)
    has_audio = any(s.get("codec_type") == "audio" for s in streams)
    if require_video and not has_video:
        return False, "Verified output is missing a video stream."
    if require_audio and not has_audio:
        return False, "Verified output is missing an audio stream."

    out_dur_raw = (data.get("format") or {}).get("duration")
    if out_dur_raw is None:
        for stream in streams:
            if stream.get("duration") is not None:
                out_dur_raw = stream["duration"]
                break

    try:
        out_duration = float(out_dur_raw) if out_dur_raw is not None else 0.0
    except (TypeError, ValueError):
        out_duration = 0.0

    if out_duration <= 0:
        return False, f"Verified output has invalid duration: {out_dur_raw}"

    if src_duration > 0:
        tolerance = max(2.0, src_duration * 0.02)
        if abs(out_duration - src_duration) > tolerance:
            return (
                False,
                f"Duration mismatch: source={src_duration:.2f}s, output={out_duration:.2f}s (tolerance ±{tolerance:.2f}s).",
            )

    return True, "OK"


# --- SVT-AV1 & ab-av1 v0.12 Helpers ---

@dataclass(frozen=True, slots=True)
class AbAv1Capabilities:
    """Detected CLI flags supported by the installed `ab-av1` executable."""

    has_preset: bool = True
    has_pix_format: bool = True
    has_svt: bool = False
    has_enc: bool = True
    has_stdout_format: bool = False
    has_min_xpsnr: bool = False
    has_xpsnr_pix_format: bool = False
    has_temp_dir: bool = True


@dataclass(frozen=True, slots=True)
class AbAv1Result:
    """Parsed result from `ab-av1 crf-search`."""

    crf: float
    percent: float
    metric_name: str = "vmaf"
    metric_score: float | None = None


_ab_av1_caps_cache: AbAv1Capabilities | None = None


def probe_ab_av1_capabilities(*, force_refresh: bool = False) -> AbAv1Capabilities:
    """Inspect `ab-av1 crf-search --help` once so flags match the installed version."""
    global _ab_av1_caps_cache
    if _ab_av1_caps_cache is not None and not force_refresh:
        return _ab_av1_caps_cache

    res = run_cmd(["ab-av1", "crf-search", "--help"], show_cmd=False, timeout=15)
    if res is None or res.returncode != 0:
        _ab_av1_caps_cache = AbAv1Capabilities()
        return _ab_av1_caps_cache

    help_text = f"{res.stdout}\n{res.stderr}"
    _ab_av1_caps_cache = AbAv1Capabilities(
        has_preset="--preset" in help_text,
        has_pix_format="--pix-format" in help_text,
        has_svt=bool(re.search(r"--svt\b", help_text)),
        has_enc=bool(re.search(r"--enc\b", help_text)),
        has_stdout_format="--stdout-format" in help_text,
        has_min_xpsnr="--min-xpsnr" in help_text,
        has_xpsnr_pix_format="--xpsnr-pix-format" in help_text,
        has_temp_dir="--temp-dir" in help_text,
    )
    logger.debug(f"Detected ab-av1 capabilities: {_ab_av1_caps_cache}")
    return _ab_av1_caps_cache


def build_svtav1_params(
    profile: EncodingProfile,
    *,
    lp_override: int | None = None,
) -> str:
    """Build `key=value:...` SVT-AV1 parameter string with `lp` validated to `[0, 6]`."""
    params: dict[str, int | str] = dict(profile.svtav1_params)
    effective_lp = lp_override if lp_override is not None else profile.lp
    if effective_lp is not None and effective_lp > 0:
        clamped_lp = max(0, min(6, int(effective_lp)))
        if clamped_lp != effective_lp:
            logger.warning(f"SVT-AV1 `lp` value {effective_lp} out of range [0, 6]; clamped to {clamped_lp}.")
        params["lp"] = clamped_lp
    elif "lp" in params:
        raw_lp = safe_int(params["lp"], 0)
        if raw_lp <= 0:
            params.pop("lp", None)
        else:
            params["lp"] = min(6, raw_lp)

    return ":".join(f"{k}={v}" for k, v in params.items())


def build_ab_av1_crf_search_cmd(
    *,
    input_path: Path,
    profile: EncodingProfile,
    caps: AbAv1Capabilities | None = None,
    preset_override: int | None = None,
    lp_override: int | None = None,
    vmaf_override: int | None = None,
    use_xpsnr: bool = False,
    temp_dir: Path | None = None,
) -> list[str]:
    """Construct an `ab-av1 crf-search` command aligned with FFmpeg profile settings."""
    effective_caps = caps or probe_ab_av1_capabilities()
    effective_preset = preset_override if preset_override is not None else profile.preset
    svt_params = build_svtav1_params(profile, lp_override=lp_override)

    cmd = [
        "ab-av1",
        "crf-search",
        "-e",
        profile.encoder,
        "-i",
        str(input_path.resolve()),
        "--sample-every",
        profile.sample_every,
        "--max-encoded-percent",
        str(profile.max_encoded_percent),
    ]

    if use_xpsnr and effective_caps.has_min_xpsnr:
        cmd.extend(["--min-xpsnr", str(profile.target_xpsnr)])
        # Avoid 10-bit vertical-video XPSNR anomalies in FFmpeg when flag is available.
        if effective_caps.has_xpsnr_pix_format:
            cmd.extend(["--xpsnr-pix-format", "yuv420p"])
    else:
        target_vmaf = vmaf_override if vmaf_override is not None else profile.target_vmaf
        cmd.extend(["--min-vmaf", str(target_vmaf)])

    if effective_caps.has_preset:
        cmd.extend(["--preset", str(effective_preset)])
    if effective_caps.has_pix_format and profile.pix_fmt:
        cmd.extend(["--pix-format", profile.pix_fmt])
    if svt_params and "svtav1" in profile.encoder.lower():
        if effective_caps.has_svt:
            cmd.extend(["--svt", svt_params])
        elif effective_caps.has_enc:
            cmd.extend(["--enc", f"svtav1-params={svt_params}"])
    if temp_dir is not None and effective_caps.has_temp_dir:
        cmd.extend(["--temp-dir", str(temp_dir.resolve())])
    if effective_caps.has_stdout_format:
        cmd.extend(["--stdout-format", "json"])

    return cmd


def _parse_ab_av1_json_payload(text: str) -> AbAv1Result | None:
    """Parse JSON or NDJSON output from `ab-av1 crf-search` if present."""
    candidates = [line.strip() for line in text.splitlines() if line.strip().startswith("{")]
    for candidate in reversed(candidates):
        try:
            payload = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        crf_raw = payload.get("crf")
        pct_raw = (
            payload.get("predicted_encode_percent")
            if payload.get("predicted_encode_percent") is not None
            else payload.get("percent", payload.get("ratio"))
        )
        if crf_raw is None or pct_raw is None:
            continue
        try:
            crf = float(crf_raw)
            percent = float(pct_raw)
        except (TypeError, ValueError):
            continue

        if "xpsnr" in payload and payload["xpsnr"] is not None:
            return AbAv1Result(
                crf=crf,
                percent=percent,
                metric_name="xpsnr",
                metric_score=float(payload["xpsnr"]),
            )
        vmaf_raw = payload.get("vmaf")
        return AbAv1Result(
            crf=crf,
            percent=percent,
            metric_name="vmaf",
            metric_score=float(vmaf_raw) if vmaf_raw is not None else None,
        )
    return None


def parse_ab_av1_output(
    stdout: str,
    *,
    max_encoded_percent: int = 97,
    metric_name: str = "vmaf",
) -> AbAv1Result:
    """Parse `ab-av1 crf-search` stdout (JSON/NDJSON or text, supporting float CRF)."""
    json_result = _parse_ab_av1_json_payload(stdout)
    if json_result is not None:
        result = json_result
    else:
        stdout_lower = stdout.lower()
        crf_match = re.search(r"\bcrf\s+(\d+(?:\.\d+)?)", stdout_lower)
        pct_match = re.search(r"\((\d+(?:\.\d+)?)%\)", stdout_lower) or re.search(
            r"\bratio\s+(\d+(?:\.\d+)?)%", stdout_lower
        )
        if not crf_match or not pct_match:
            raise CRFSearchFailedException("Could not parse CRF and/or Ratio from ab-av1 output.")

        score_match = re.search(r"\b(?:vmaf|xpsnr)\s+(\d+(?:\.\d+)?)", stdout_lower)
        detected_metric = (
            "xpsnr" if "xpsnr" in stdout_lower and "vmaf" not in stdout_lower else metric_name
        )
        result = AbAv1Result(
            crf=float(crf_match.group(1)),
            percent=float(pct_match.group(1)),
            metric_name=detected_metric,
            metric_score=float(score_match.group(1)) if score_match else None,
        )

    if result.crf <= 0 or result.percent <= 0 or result.percent > max_encoded_percent + 15:
        raise CRFSearchFailedException(
            f"Invalid results from ab-av1: CRF {result.crf}, Ratio {result.percent}%"
        )
    return result


# --- Whisper Language Detection (cached model + detect_language) ---

WHISPER_PARAMS_HIGH_VRAM: dict[str, str] = {
    "whisper_model_size": "large-v3-turbo",
    "whisper_device": "cuda",
    "whisper_compute_type": "float16",
}
WHISPER_PARAMS_LOW_VRAM_CUDA: dict[str, str] = {
    "whisper_model_size": "medium",
    "whisper_device": "cuda",
    "whisper_compute_type": "int8_float16",
}
WHISPER_PARAMS_CPU: dict[str, str] = {
    "whisper_model_size": "base",
    "whisper_device": "cpu",
    "whisper_compute_type": "int8",
}

_whisper_params_to_use: dict[str, str] | None = None
_whisper_model_cache: dict[tuple[str, str, str], Any] = {}
_whisper_local_lock = threading.Lock()
_whisper_shared_lock: Any | None = None


def set_whisper_shared_lock(lock: Any | None) -> None:
    """Install a cross-process lock to serialize CUDA Whisper inference across workers."""
    global _whisper_shared_lock
    _whisper_shared_lock = lock


def _get_gpu_info_nvidia_smi() -> tuple[float | None, str | None]:
    """Query GPU VRAM (GiB) and name via `nvidia-smi`."""
    try:
        result = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.total,gpu_name", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            check=True,
            encoding="utf-8",
            timeout=10,
        )
        first_line = result.stdout.strip().splitlines()[0]
        vram_mb_str, gpu_name = [part.strip() for part in first_line.split(",", maxsplit=1)]
        vram_gb = int(vram_mb_str) / 1024.0
        logger.info(f"nvidia-smi detected GPU: {gpu_name} ({vram_gb:.2f} GiB VRAM)")
        return vram_gb, gpu_name.lower()
    except (FileNotFoundError, subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError, IndexError) as exc:
        if isinstance(exc, FileNotFoundError):
            logger.info("nvidia-smi not found. Using CPU fallback for Whisper language detection.")
        else:
            logger.warning(f"Could not query GPU info via nvidia-smi: {exc}")
        return None, None


def get_whisper_params() -> dict[str, str]:
    """Select and cache Whisper model parameters based on available VRAM."""
    global _whisper_params_to_use
    if _whisper_params_to_use is None:
        vram_gb, gpu_name = _get_gpu_info_nvidia_smi()
        if vram_gb is not None and gpu_name is not None:
            _whisper_params_to_use = (
                WHISPER_PARAMS_HIGH_VRAM.copy()
                if vram_gb > 10
                else WHISPER_PARAMS_LOW_VRAM_CUDA.copy()
            )
        else:
            _whisper_params_to_use = WHISPER_PARAMS_CPU.copy()
        logger.info(f"Whisper parameters selected: {_whisper_params_to_use}")
    return _whisper_params_to_use


def _get_whisper_model(params: dict[str, str]) -> Any:
    """Return a cached `WhisperModel` instance for the current worker process."""
    key = (
        params["whisper_model_size"],
        params["whisper_device"],
        params["whisper_compute_type"],
    )
    if key not in _whisper_model_cache:
        from faster_whisper import WhisperModel

        logger.info(f"Loading Whisper model {key[0]} on {key[1]} ({key[2]})...")
        _whisper_model_cache[key] = WhisperModel(
            key[0],
            device=key[1],
            compute_type=key[2],
        )
    return _whisper_model_cache[key]


def detect_audio_language_single(
    input_media_file: Path,
    audio_stream_info: dict[str, Any],
    start_time_seconds: int,
    segment_duration_seconds: int,
    temp_work_dir_override: Path | None = None,
) -> str:
    """Extract a short 16 kHz mono WAV segment and detect language without full transcription."""
    params = get_whisper_params()
    default_lang = "und"
    stream_index = audio_stream_info.get("index")
    if stream_index is None:
        logger.error("Audio stream 'index' missing; cannot detect language.")
        return default_lang

    effective_temp_dir = (
        temp_work_dir_override
        if temp_work_dir_override and temp_work_dir_override.is_dir()
        else None
    )

    try:
        with tempfile.TemporaryDirectory(
            prefix=".temp_detect_lang_",
            dir=effective_temp_dir,
        ) as temp_dir_str:
            temp_audio_file = Path(temp_dir_str) / f"{input_media_file.stem}_segment.wav"
            ffmpeg_cmd = [
                "ffmpeg",
                "-y",
                "-ss",
                str(max(0, start_time_seconds)),
                "-t",
                str(segment_duration_seconds),
                "-i",
                str(input_media_file.resolve()),
                "-map",
                f"0:{stream_index}",
                "-vn",
                "-c:a",
                "pcm_s16le",
                "-ar",
                "16000",
                "-ac",
                "1",
                str(temp_audio_file.resolve()),
            ]
            res = run_cmd(ffmpeg_cmd, src_file_for_log=input_media_file, show_cmd=__debug__)
            if not res or res.returncode != 0 or not temp_audio_file.is_file() or temp_audio_file.stat().st_size == 0:
                logger.error(f"Failed extracting WAV segment for language detection: {input_media_file.name}")
                return default_lang

            lock_ctx = _whisper_shared_lock if _whisper_shared_lock is not None else nullcontext()
            with _whisper_local_lock, lock_ctx:
                from faster_whisper.audio import decode_audio

                model = _get_whisper_model(params)
                waveform = decode_audio(str(temp_audio_file))
                detected_lang, prob, _all_probs = model.detect_language(
                    audio=waveform,
                    vad_filter=True,
                    language_detection_segments=1,
                    language_detection_threshold=0.5,
                )
            logger.debug(
                f"Detected language for {input_media_file.name} stream {stream_index}: "
                f"{detected_lang} (prob={prob:.2f})"
            )
            return str(detected_lang).lower()
    except Exception as exc:
        logger.error(f"Language detection error for {input_media_file.name}: {exc}")
        return default_lang


def detect_audio_language_multi_segments(
    input_media_file: Path,
    audio_stream_info: dict[str, Any],
    num_segments_to_check: int = 0,
    total_media_duration_seconds: int = 0,
    temp_work_dir_override: Path | None = None,
) -> str:
    """Detect dominant audio language via majority vote over multiple segments."""
    stream_duration_sec = total_media_duration_seconds or safe_int(audio_stream_info.get("duration"), 0)

    if stream_duration_sec < 180:
        start_offset = max(0, (stream_duration_sec - 30) // 2)
        return detect_audio_language_single(
            input_media_file,
            audio_stream_info,
            start_offset,
            30,
            temp_work_dir_override=temp_work_dir_override,
        )

    effective_num_segments = (
        max(1, min(int((stream_duration_sec - 60) / 40), 3))
        if num_segments_to_check == 0
        else num_segments_to_check
    )

    detected_languages: list[str] = []
    for i in range(effective_num_segments):
        progress = i / (effective_num_segments - 1) if effective_num_segments > 1 else 0.5
        start_time = 60 + int((stream_duration_sec - 90) * progress)
        lang_code = detect_audio_language_single(
            input_media_file,
            audio_stream_info,
            start_time,
            30,
            temp_work_dir_override=temp_work_dir_override,
        )
        if lang_code and lang_code != "und":
            detected_languages.append(lang_code)

    if not detected_languages:
        return "und"

    language_counts = Counter(detected_languages)
    most_common_lang, count = language_counts.most_common(1)[0]
    logger.info(
        f"Dominant language for {input_media_file.name}: {most_common_lang} "
        f"({count}/{len(detected_languages)} segments, counts={dict(language_counts)})"
    )
    return most_common_lang
