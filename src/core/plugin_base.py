"""Domain-agnostic plugin contracts (ABCs) and immutable DTOs.

Future organizer domains (e.g., documents/PDFs/archives) implement these exact
interfaces without modifying ``src/core/``.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(slots=True, frozen=True)
class FileRecord:
    """Domain-agnostic representation of a cataloged file on disk."""

    id: int | None
    source_folder_id: int
    abs_path: str
    rel_path: str
    file_name: str
    extension: str
    file_type: str
    category: str
    file_size: int
    mtime_ns: int
    ctime_ns: int
    atime_ns: int
    is_junk: bool = False
    junk_reason: str = ""
    partial_hash: str | None = None
    blake3_hash: str | None = None
    hash_stage: int = 0
    pair_group_id: str | None = None
    device_platform: str = ""
    capture_app: str = ""
    source_missing: bool = False
    is_downloaded_video: bool = False
    is_social_media: bool = False


@dataclass(slots=True, frozen=True)
class ClassificationResult:
    """Output produced by a ``FileClassifier`` for a discovered path."""

    supported: bool
    file_type: str
    category: str
    is_junk: bool = False
    junk_reason: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True, frozen=True)
class MetadataRecord:
    """Structured metadata extracted read-only for a single file."""

    capture_date: str | None = None
    date_source: str = "none"
    date_confidence: str = "none"
    camera_make: str | None = None
    camera_model: str | None = None
    normalized_device: str | None = None
    device_source: str = "none"
    device_platform: str = "Other"
    capture_app: str = ""
    is_downloaded_video: bool = False
    is_social_media: bool = False
    width: int | None = None
    height: int | None = None
    duration_sec: float | None = None
    video_codec: str | None = None
    audio_codec: str | None = None
    frame_rate: float | None = None
    gps_lat: float | None = None
    gps_lon: float | None = None
    location_place: str | None = None
    location_city: str | None = None
    location_district: str | None = None
    location_state: str | None = None
    location_country: str | None = None
    location_country_code: str | None = None
    location_source: str | None = None
    orientation: str | None = None
    is_screenshot: bool = False
    screenshot_score: float = 0.0
    screenshot_signals: dict[str, Any] = field(default_factory=dict)
    raw_exif: dict[str, Any] = field(default_factory=dict)
    raw_ffprobe: dict[str, Any] = field(default_factory=dict)
    extractor_used: str = "none"


@dataclass(slots=True, frozen=True)
class EnrichmentResult:
    """Optional AI/semantic enrichment record stored strictly in SQLite."""

    blake3_hash: str
    model_name: str
    caption: str = ""
    tags: tuple[str, ...] = ()
    category: str = ""
    event_label: str = ""
    scene_type: str = ""
    quality_notes: str = ""
    normalized_device_ai: str = ""
    is_screenshot_ai: bool | None = None
    is_junk_ai: bool | None = None
    raw_response: dict[str, Any] = field(default_factory=dict)
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass(slots=True, frozen=True)
class ExportContext:
    """Runtime context provided to folder and naming strategies."""

    destination_root: Path
    strategy_name: str
    naming_template: str
    split_screenshots: bool = True
    split_videos: bool = False
    group_by_platform: bool = False
    pair_stem_map: dict[str, str] = field(default_factory=dict)
    max_path_length: int = 255
    max_filename_length: int = 120


@dataclass(slots=True, frozen=True)
class ExportPlanItem:
    """Planned export action for a single source file."""

    file_id: int
    source_path: str
    destination_path: str
    source_size: int
    source_hash: str | None
    collision_action: str  # "copy" | "skip_duplicate" | "skip_identical" | "rename_suffix"
    path_warning: bool = False
    truncated: bool = False
    capture_date: str | None = None
    ctime_ns: int = 0
    mtime_ns: int = 0
    atime_ns: int = 0
    metadata: MetadataRecord | None = None
    enrichment: EnrichmentResult | None = None
    reason: str = ""


class FileClassifier(ABC):
    """Classifies filesystem paths for a specific domain plugin."""

    @abstractmethod
    def classify(
        self,
        path: Path,
        file_size: int,
        *,
        is_hidden: bool = False,
        is_system: bool = False,
    ) -> ClassificationResult:
        """Classify a single file path without mutating it."""


class MetadataExtractor(ABC):
    """Extracts domain metadata read-only and optionally writes destination sidecars."""

    @abstractmethod
    def extract(self, file_record: FileRecord) -> MetadataRecord:
        """Extract metadata from ``file_record.abs_path`` in strictly read-only mode."""

    def extract_batch(self, file_records: list[FileRecord]) -> dict[str, MetadataRecord]:
        """Extract metadata for a batch of files (override for persistent tool pools)."""
        return {rec.abs_path: self.extract(rec) for rec in file_records}

    def write_destination_metadata(
        self,
        destination_path: Path,
        metadata: MetadataRecord | None,
        enrichment: EnrichmentResult | None = None,
        *,
        embed_tags: bool = True,
        original_filename: str = "",
        write_sidecar: bool = False,
        sidecar_for_raw: bool = True,
        write_ai_xmp: bool = True,
    ) -> bool:
        """Optionally write sidecar/embedded metadata strictly to a destination copy."""
        written, _sidecar, _modified = self.write_destination_metadata_ex(
            destination_path,
            metadata,
            enrichment,
            embed_tags=embed_tags,
            original_filename=original_filename,
            write_sidecar=write_sidecar,
            sidecar_for_raw=sidecar_for_raw,
            write_ai_xmp=write_ai_xmp,
        )
        return written

    def write_destination_metadata_ex(
        self,
        destination_path: Path,
        metadata: MetadataRecord | None,
        enrichment: EnrichmentResult | None = None,
        *,
        embed_tags: bool = True,
        original_filename: str = "",
        write_sidecar: bool = False,
        sidecar_for_raw: bool = True,
        write_ai_xmp: bool = True,
    ) -> tuple[bool, Path | None, bool]:
        """Write destination XMP metadata and report ``(ok, sidecar_path, modified_media_bytes)``."""
        return False, None, False

    def terminate_active(self) -> None:  # noqa: B027
        """Immediately kill any in-flight subprocesses owned by this extractor."""

    def close(self) -> None:  # noqa: B027
        """Release any persistent subprocesses or resources."""


class FolderStrategy(ABC):
    """Computes relative destination folder paths for cataloged items."""

    name: str
    description: str

    @abstractmethod
    def compute_relative_folder(
        self,
        file_record: FileRecord,
        metadata: MetadataRecord | None,
        context: ExportContext,
        enrichment: EnrichmentResult | None = None,
    ) -> Path:
        """Return a relative destination directory path (never absolute)."""


class NamingStrategy(ABC):
    """Builds deterministic, Windows-safe filenames for exported items."""

    name: str
    description: str

    @abstractmethod
    def build_filename(
        self,
        file_record: FileRecord,
        metadata: MetadataRecord | None,
        context: ExportContext,
        enrichment: EnrichmentResult | None = None,
    ) -> str:
        """Return a sanitized destination filename including original extension."""


class DomainPlugin(ABC):
    """Top-level bundle registered by a domain plugin (media, documents, etc.)."""

    plugin_id: str
    display_name: str
    version: str

    @property
    @abstractmethod
    def classifier(self) -> FileClassifier:
        """Return the domain file classifier."""

    @property
    @abstractmethod
    def extractor(self) -> MetadataExtractor:
        """Return the domain metadata extractor."""

    @abstractmethod
    def list_folder_strategies(self) -> list[FolderStrategy]:
        """Return available folder organization strategies."""

    @abstractmethod
    def list_naming_strategies(self) -> list[NamingStrategy]:
        """Return available filename building strategies."""

    def get_folder_strategy(self, name: str) -> FolderStrategy:
        """Look up a folder strategy by name, falling back to the first strategy."""
        strategies = self.list_folder_strategies()
        for strategy in strategies:
            if strategy.name == name:
                return strategy
        return strategies[0]

    def get_naming_strategy(self, name: str) -> NamingStrategy:
        """Look up a naming strategy by name, falling back to the first strategy."""
        strategies = self.list_naming_strategies()
        for strategy in strategies:
            if strategy.name == name:
                return strategy
        return strategies[0]

    def close(self) -> None:
        """Clean up plugin resources on shutdown."""
        self.extractor.close()
