"""Custom exception hierarchy for Smart Encoder."""


class SmartEncoderException(Exception):
    """Base exception for all Smart Encoder errors."""


class PreprocessingException(SmartEncoderException):
    """Base exception raised during media preprocessing."""


class SkippedFileException(PreprocessingException):
    """Control-flow exception indicating a file was intentionally skipped."""


class FileAlreadyEncodedException(SkippedFileException):
    """Raised when a file already contains the encoded metadata comment tag."""


class FileOversizedException(SkippedFileException):
    """Raised when a file is skipped due to oversized output prevention."""


class BitRateTooLowException(SkippedFileException):
    """Raised when source bitrate is at or below the configured skip threshold."""


class FormatExcludedException(SkippedFileException):
    """Raised when source video codec is excluded (e.g., already AV1)."""


class NoStreamsFoundException(SkippedFileException):
    """Raised when no processable streams exist in the source file."""


class CRFSearchFailedException(PreprocessingException):
    """Raised when `ab-av1 crf-search` fails or emits unparseable output."""


class UnexpectedPreprocessingException(PreprocessingException):
    """Raised for unexpected failures during preprocessing."""


class NoAudioStreamException(PreprocessingException):
    """Raised when no suitable audio stream exists and `--allow-no-audio` is unset."""


class MediaFileException(SmartEncoderException):
    """Base exception for media probing and initialization errors."""


class NoDurationFoundException(MediaFileException):
    """Raised when a positive duration cannot be determined from probe data."""


class EncodingException(SmartEncoderException):
    """Base exception raised during FFmpeg encoding."""


class MP4MKVEncodeFailException(EncodingException):
    """Raised when both MP4 and MKV encoding attempts fail."""
