"""MediaDomainPlugin binding formats, junk filtering, metadata, and strategies."""

from __future__ import annotations

from pathlib import Path

from src.core.paths import resolve_binary
from src.core.plugin_base import (
    ClassificationResult,
    DomainPlugin,
    FileClassifier,
    FolderStrategy,
    MetadataExtractor,
    NamingStrategy,
)

from .formats import classify_extension
from .junk_filter import detect_junk
from .metadata import MediaMetadataExtractor
from .strategies import default_folder_strategies, default_naming_strategies


class MediaFileClassifier(FileClassifier):
    """Photo, RAW, video, and junk classifier implementing core ``FileClassifier``."""

    def __init__(self, *, detect_presets: bool = True) -> None:
        self._detect_presets = detect_presets

    def set_detect_presets(self, enabled: bool) -> None:
        self._detect_presets = enabled

    def classify(
        self,
        path: Path,
        file_size: int,
        *,
        is_hidden: bool = False,
        is_system: bool = False,
    ) -> ClassificationResult:
        is_junk, reason = detect_junk(
            path,
            file_size,
            is_hidden=is_hidden,
            is_system=is_system,
            detect_presets=self._detect_presets,
        )
        supported, file_type, category = classify_extension(path.suffix)
        if is_junk:
            return ClassificationResult(
                supported=supported,
                file_type=file_type,
                category="junk" if not supported else category,
                is_junk=True,
                junk_reason=reason,
            )
        return ClassificationResult(
            supported=supported,
            file_type=file_type,
            category=category,
            is_junk=False,
        )


class MediaDomainPlugin(DomainPlugin):
    """Photo & Video organizer plugin for MediaVault."""

    plugin_id = "media"
    display_name = "Photos & Videos"
    version = "0.1.0"

    def __init__(
        self,
        *,
        exiftool_override: str = "",
        ffprobe_override: str = "",
        ffmpeg_override: str = "",
        screenshot_threshold: float = 0.60,
        detect_editing_presets: bool = True,
    ) -> None:
        self._exiftool_override = exiftool_override
        self._ffprobe_override = ffprobe_override
        self._ffmpeg_override = ffmpeg_override
        self._screenshot_threshold = screenshot_threshold
        self._detect_editing_presets = detect_editing_presets
        self._classifier = MediaFileClassifier(detect_presets=detect_editing_presets)
        self._extractor = MediaMetadataExtractor(
            exiftool_override=exiftool_override,
            ffprobe_override=ffprobe_override,
            screenshot_threshold=screenshot_threshold,
        )

    @property
    def classifier(self) -> FileClassifier:
        return self._classifier

    @property
    def extractor(self) -> MetadataExtractor:
        return self._extractor

    def list_folder_strategies(self) -> list[FolderStrategy]:
        return default_folder_strategies()

    def list_naming_strategies(self) -> list[NamingStrategy]:
        return default_naming_strategies()

    def get_tool_status(self) -> dict[str, str | None]:
        """Return resolved paths for ExifTool, ffprobe, and ffmpeg (or None)."""
        exif = resolve_binary("exiftool.exe", self._exiftool_override or None)
        ffp = resolve_binary("ffprobe.exe", self._ffprobe_override or None)
        ffm = resolve_binary("ffmpeg.exe", self._ffmpeg_override or None)
        return {
            "exiftool": str(exif) if exif else None,
            "ffprobe": str(ffp) if ffp else None,
            "ffmpeg": str(ffm) if ffm else None,
        }

    def reconfigure(
        self,
        *,
        exiftool_override: str = "",
        ffprobe_override: str = "",
        ffmpeg_override: str = "",
        screenshot_threshold: float = 0.60,
        detect_editing_presets: bool | None = None,
    ) -> None:
        """Close old persistent extractors and rebuild with updated binary paths."""
        self._extractor.close()
        self._exiftool_override = exiftool_override
        self._ffprobe_override = ffprobe_override
        self._ffmpeg_override = ffmpeg_override
        self._screenshot_threshold = screenshot_threshold
        if detect_editing_presets is not None:
            self._detect_editing_presets = detect_editing_presets
            self._classifier.set_detect_presets(detect_editing_presets)
        self._extractor = MediaMetadataExtractor(
            exiftool_override=exiftool_override,
            ffprobe_override=ffprobe_override,
            screenshot_threshold=screenshot_threshold,
        )
