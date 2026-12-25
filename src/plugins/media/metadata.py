"""Persistent ExifTool (-stay_open) + ffprobe extractor, Pillow fallback, and XMP writer."""

from __future__ import annotations

import contextlib
import json
import os
import queue
import re
import subprocess
import threading
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

from src.core.logging_config import get_logger
from src.core.paths import resolve_binary, to_extended_path
from src.core.plugin_base import EnrichmentResult, FileRecord, MetadataExtractor, MetadataRecord

from .date_resolver import resolve_capture_date
from .device_detector import detect_device
from .screenshot_detector import classify_screenshot

logger = get_logger(__name__)

# Register HEIC/HEIF support globally when pillow-heif is available.
try:
    import pillow_heif

    pillow_heif.register_heif_opener()
except Exception:
    logger.debug("pillow-heif opener not registered; HEIC fallback disabled.")

_EXIFTOOL_READY = "{ready}"
_ISO6709_RE = re.compile(r"([+-]\d+(?:\.\d+)?)([+-]\d+(?:\.\d+)?)")
_NO_WINDOW_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


class ExifToolClient:
    """Thread-safe persistent ``exiftool -stay_open True -@ -`` wrapper with read timeout."""

    def __init__(self, executable: Path, *, timeout_sec: float = 30.0) -> None:
        self.executable = executable
        self.timeout_sec = timeout_sec
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._stdout_queue: queue.Queue[str | None] = queue.Queue()
        self._reader_thread: threading.Thread | None = None

    def _start_reader(self, proc: subprocess.Popen[str]) -> None:
        q: queue.Queue[str | None] = queue.Queue()
        self._stdout_queue = q

        def _pump() -> None:
            assert proc.stdout is not None
            try:
                for line in proc.stdout:
                    q.put(line)
            except Exception:
                pass
            finally:
                q.put(None)

        thread = threading.Thread(target=_pump, name="exiftool-stdout", daemon=True)
        thread.start()
        self._reader_thread = thread

    def _ensure_started(self) -> subprocess.Popen[str]:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        self._proc = subprocess.Popen(
            [
                str(self.executable),
                "-stay_open",
                "True",
                "-@",
                "-",
                "-common_args",
                "-charset",
                "filename=UTF8",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=_NO_WINDOW_FLAGS,
        )
        self._start_reader(self._proc)
        logger.info("Started persistent ExifTool process: %s", self.executable)
        return self._proc

    def execute(self, args: list[str]) -> str:
        """Run one ExifTool command with enforced timeout and automatic restart on hang/crash."""
        with self._lock:
            for attempt in range(2):
                try:
                    was_running = self._proc is not None and self._proc.poll() is None
                    proc = self._ensure_started()
                    assert proc.stdin is not None
                    # Drain stale lines only when reusing an existing running session.
                    if was_running:
                        while not self._stdout_queue.empty():
                            with contextlib.suppress(queue.Empty):
                                self._stdout_queue.get_nowait()

                    payload = "\n".join(args) + "\n-execute\n"
                    proc.stdin.write(payload)
                    proc.stdin.flush()

                    lines: list[str] = []
                    while True:
                        try:
                            line = self._stdout_queue.get(timeout=self.timeout_sec)
                        except queue.Empty as exc:
                            raise TimeoutError(
                                f"ExifTool timed out after {self.timeout_sec:.1f}s."
                            ) from exc
                        if line is None:
                            raise BrokenPipeError("ExifTool stdout closed unexpectedly.")
                        if line.strip() == _EXIFTOOL_READY:
                            break
                        lines.append(line)
                    return "".join(lines)
                except (OSError, BrokenPipeError, TimeoutError) as exc:
                    logger.warning("ExifTool command failed (attempt %d): %s", attempt + 1, exc)
                    self.close()
            raise RuntimeError("Persistent ExifTool process failed after restart.")

    def read_metadata_batch(self, paths: list[str]) -> dict[str, dict[str, Any]]:
        """Extract JSON metadata for a batch of file paths in one ExifTool invocation."""
        if not paths:
            return {}
        raw = self.execute(["-json", "-n", "-G1", "-struct", *paths])
        if not raw.strip():
            return {}
        parsed = json.loads(raw)
        result: dict[str, dict[str, Any]] = {}
        for item in parsed:
            src = item.get("SourceFile")
            if src:
                result[os.path.normcase(os.path.abspath(str(src)))] = item
        return result

    def write_xmp_tags(self, destination_path: Path, tags: dict[str, str | list[str]]) -> bool:
        """Embed XMP/IPTC tags into a **destination copy only** via ExifTool."""
        args = ["-overwrite_original_in_place", "-P"]
        for key, value in tags.items():
            if isinstance(value, list):
                for entry in value:
                    if entry:
                        args.append(f"-{key}={entry}")
            elif value:
                args.append(f"-{key}={value}")
        args.append(str(destination_path))
        try:
            self.execute(args)
            return True
        except Exception as exc:
            logger.warning("ExifTool tag write failed on %s: %s", destination_path, exc)
            return False

    def close(self) -> None:
        """Gracefully terminate the persistent ExifTool subprocess."""
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.poll() is None and proc.stdin is not None:
                proc.stdin.write("-stay_open\nFalse\n")
                proc.stdin.flush()
                proc.wait(timeout=3.0)
        except Exception:
            with contextlib.suppress(OSError):
                proc.kill()


class FfprobeClient:
    """Subprocess wrapper around ``ffprobe`` returning parsed video/audio stream metadata."""

    def __init__(self, executable: Path, *, timeout_sec: float = 20.0) -> None:
        self.executable = executable
        self.timeout_sec = timeout_sec

    def probe(self, path: str | Path) -> dict[str, Any]:
        """Run ffprobe read-only on a media file and return parsed JSON dict."""
        cmd = [
            str(self.executable),
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(path),
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.timeout_sec,
                check=False,
                creationflags=_NO_WINDOW_FLAGS,
            )
            if proc.returncode != 0 or not proc.stdout.strip():
                return {}
            data = json.loads(proc.stdout)
            return data if isinstance(data, dict) else {}
        except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
            logger.debug("ffprobe failed for %s: %s", path, exc)
            return {}


def _extract_pillow_exif(path: str | Path) -> dict[str, Any]:
    """Fallback image metadata reader using Pillow + pillow-heif + piexif."""
    info: dict[str, Any] = {}
    ext = to_extended_path(path)
    try:
        with Image.open(ext) as img:
            info["ImageWidth"], info["ImageHeight"] = img.size
            exif_data = img.getexif()
            if exif_data:
                from PIL import ExifTags

                for tag_id, value in exif_data.items():
                    name = ExifTags.TAGS.get(tag_id, str(tag_id))
                    info[name] = _json_safe_value(value)
                # Also extract ExifIFD (0x8769) where DateTimeOriginal/ExposureTime live.
                try:
                    exif_ifd = exif_data.get_ifd(0x8769)
                    for tag_id, value in exif_ifd.items():
                        name = ExifTags.TAGS.get(tag_id, str(tag_id))
                        info[name] = _json_safe_value(value)
                except Exception:
                    pass
                # GPS IFD (0x8825)
                try:
                    gps_ifd = exif_data.get_ifd(0x8825)
                    lat, lon = _parse_pillow_gps(gps_ifd)
                    if lat is not None and lon is not None:
                        info["GPSLatitude"] = lat
                        info["GPSLongitude"] = lon
                except Exception:
                    pass
            # Supplement orientation width/height if needed.
            try:
                transposed = ImageOps.exif_transpose(img)
                info["ImageWidth"], info["ImageHeight"] = transposed.size
            except Exception:
                pass
    except Exception as exc:
        logger.debug("Pillow fallback metadata failed for %s: %s", path, exc)
    return info


def _json_safe_value(val: Any) -> Any:
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="ignore").strip("\x00 ")
    if isinstance(val, tuple):
        return [_json_safe_value(v) for v in val]
    if hasattr(val, "numerator") and hasattr(val, "denominator"):
        try:
            return float(val)
        except Exception:
            return str(val)
    if isinstance(val, (str, int, float, bool)) or val is None:
        return val
    return str(val)


def _dms_to_deg(values: Any, ref: str | None) -> float | None:
    try:
        d, m, s = (float(v) for v in values)
        deg = d + (m / 60.0) + (s / 3600.0)
        if ref and ref.upper() in {"S", "W"}:
            deg = -deg
        return round(deg, 6)
    except Exception:
        return None


def _parse_pillow_gps(gps_ifd: dict[Any, Any]) -> tuple[float | None, float | None]:
    lat_ref = gps_ifd.get(1)
    lat_vals = gps_ifd.get(2)
    lon_ref = gps_ifd.get(3)
    lon_vals = gps_ifd.get(4)
    if isinstance(lat_ref, bytes):
        lat_ref = lat_ref.decode(errors="ignore")
    if isinstance(lon_ref, bytes):
        lon_ref = lon_ref.decode(errors="ignore")
    lat = _dms_to_deg(lat_vals, lat_ref) if lat_vals else None
    lon = _dms_to_deg(lon_vals, lon_ref) if lon_vals else None
    return lat, lon


def _parse_gps_from_raw(raw_exif: dict[str, Any], raw_ffprobe: dict[str, Any]) -> tuple[float | None, float | None]:
    lat = _lookup_float(raw_exif, "GPSLatitude", "Composite:GPSLatitude", "EXIF:GPSLatitude")
    lon = _lookup_float(raw_exif, "GPSLongitude", "Composite:GPSLongitude", "EXIF:GPSLongitude")
    if lat is not None and lon is not None:
        return round(lat, 6), round(lon, 6)

    fmt_tags = (raw_ffprobe.get("format") or {}).get("tags") or {}
    loc = fmt_tags.get("location") or fmt_tags.get("com.apple.quicktime.location.ISO6709")
    if loc:
        m = _ISO6709_RE.search(str(loc))
        if m:
            try:
                return round(float(m.group(1)), 6), round(float(m.group(2)), 6)
            except ValueError:
                pass
    return None, None


def _lookup_float(raw: dict[str, Any], *keys: str) -> float | None:
    for key in keys:
        if key in raw and raw[key] not in (None, ""):
            try:
                return float(raw[key])
            except (TypeError, ValueError):
                pass
        suffix = key.split(":")[-1]
        for k, v in raw.items():
            if k.split(":")[-1] == suffix and v not in (None, ""):
                try:
                    return float(v)
                except (TypeError, ValueError):
                    pass
    return None


def _lookup_int(raw: dict[str, Any], *keys: str) -> int | None:
    val = _lookup_float(raw, *keys)
    return int(round(val)) if val is not None else None


def _parse_frame_rate(raw_rate: str | None) -> float | None:
    if not raw_rate or raw_rate in {"0/0", "N/A"}:
        return None
    if "/" in raw_rate:
        num, den = raw_rate.split("/", 1)
        try:
            den_f = float(den)
            return round(float(num) / den_f, 3) if den_f > 0 else None
        except ValueError:
            return None
    try:
        return round(float(raw_rate), 3)
    except ValueError:
        return None


def write_xmp_sidecar(
    destination_path: Path,
    metadata: MetadataRecord | None,
    enrichment: EnrichmentResult | None = None,
    *,
    original_filename: str = "",
) -> Path:
    """Write an industry-standard XMP sidecar file (with ``PreservedFileName``) next to a destination copy."""
    xmp_path = destination_path.with_suffix(destination_path.suffix + ".xmp")
    ET.register_namespace("x", "adobe:ns:meta/")
    ET.register_namespace("rdf", "http://www.w3.org/1999/02/22-rdf-syntax-ns#")
    ET.register_namespace("dc", "http://purl.org/dc/elements/1.1/")
    ET.register_namespace("xmp", "http://ns.adobe.com/xap/1.0/")
    ET.register_namespace("xmpMM", "http://ns.adobe.com/xap/1.0/mm/")
    ET.register_namespace("exif", "http://ns.adobe.com/exif/1.0/")
    ET.register_namespace("mv", "https://mediavault.local/ns/1.0/")

    xmpmeta = ET.Element("{adobe:ns:meta/}xmpmeta")
    rdf = ET.SubElement(xmpmeta, "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}RDF")
    desc = ET.SubElement(
        rdf,
        "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}Description",
        {"{http://www.w3.org/1999/02/22-rdf-syntax-ns#}about": ""},
    )

    if original_filename:
        ET.SubElement(desc, "{http://ns.adobe.com/xap/1.0/mm/}PreservedFileName").text = (
            original_filename
        )

    if metadata is not None:
        if metadata.capture_date:
            ET.SubElement(desc, "{http://ns.adobe.com/exif/1.0/}DateTimeOriginal").text = (
                metadata.capture_date
            )
            ET.SubElement(desc, "{http://ns.adobe.com/xap/1.0/}CreateDate").text = (
                metadata.capture_date
            )
        if metadata.normalized_device:
            ET.SubElement(desc, "{https://mediavault.local/ns/1.0/}Device").text = (
                metadata.normalized_device
            )
        ET.SubElement(desc, "{https://mediavault.local/ns/1.0/}DateConfidence").text = (
            metadata.date_confidence
        )
        ET.SubElement(desc, "{https://mediavault.local/ns/1.0/}IsScreenshot").text = (
            "true" if metadata.is_screenshot else "false"
        )

    if enrichment is not None:
        if enrichment.caption:
            dc_desc = ET.SubElement(desc, "{http://purl.org/dc/elements/1.1/}description")
            alt = ET.SubElement(dc_desc, "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}Alt")
            li = ET.SubElement(
                alt,
                "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}li",
                {"{http://www.w3.org/XML/1998/namespace}lang": "x-default"},
            )
            li.text = enrichment.caption
        if enrichment.tags:
            subj = ET.SubElement(desc, "{http://purl.org/dc/elements/1.1/}subject")
            bag = ET.SubElement(subj, "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}Bag")
            for tag in enrichment.tags:
                ET.SubElement(bag, "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}li").text = tag
        if enrichment.event_label:
            ET.SubElement(desc, "{https://mediavault.local/ns/1.0/}Event").text = (
                enrichment.event_label
            )
        if enrichment.scene_type:
            ET.SubElement(desc, "{https://mediavault.local/ns/1.0/}SceneType").text = (
                enrichment.scene_type
            )

    xml_bytes = ET.tostring(xmpmeta, encoding="utf-8", xml_declaration=True)
    with open(to_extended_path(xmp_path), "wb") as handle:
        handle.write(xml_bytes)
    return xmp_path


class MediaMetadataExtractor(MetadataExtractor):
    """Combines persistent ExifTool, ffprobe, and Pillow fallback with destination-only XMP."""

    def __init__(
        self,
        *,
        exiftool_override: str = "",
        ffprobe_override: str = "",
        screenshot_threshold: float = 0.60,
    ) -> None:
        self._exiftool_path = resolve_binary("exiftool.exe", exiftool_override or None)
        self._ffprobe_path = resolve_binary("ffprobe.exe", ffprobe_override or None)
        self._exiftool = ExifToolClient(self._exiftool_path) if self._exiftool_path else None
        self._ffprobe = FfprobeClient(self._ffprobe_path) if self._ffprobe_path else None
        self._screenshot_threshold = screenshot_threshold

    @property
    def has_exiftool(self) -> bool:
        return self._exiftool is not None

    @property
    def has_ffprobe(self) -> bool:
        return self._ffprobe is not None

    @property
    def exiftool_path(self) -> Path | None:
        return self._exiftool_path

    @property
    def ffprobe_path(self) -> Path | None:
        return self._ffprobe_path

    def extract(self, file_record: FileRecord) -> MetadataRecord:
        batch = self.extract_batch([file_record])
        return batch.get(file_record.abs_path, MetadataRecord())

    def extract_batch(self, file_records: list[FileRecord]) -> dict[str, MetadataRecord]:
        if not file_records:
            return {}

        exif_map: dict[str, dict[str, Any]] = {}
        extractor_label = "pillow"

        if self._exiftool is not None:
            try:
                exif_map = self._exiftool.read_metadata_batch([r.abs_path for r in file_records])
                extractor_label = "exiftool"
            except Exception as exc:
                logger.warning("ExifTool batch failed; falling back to Pillow/ffprobe: %s", exc)
                exif_map = {}

        results: dict[str, MetadataRecord] = {}
        for rec in file_records:
            norm_key = os.path.normcase(os.path.abspath(rec.abs_path))
            raw_exif = dict(exif_map.get(norm_key, {}))
            raw_ffprobe: dict[str, Any] = {}
            used: list[str] = []

            if raw_exif:
                used.append(extractor_label)
            elif rec.category == "photo":
                raw_exif = _extract_pillow_exif(rec.abs_path)
                if raw_exif:
                    used.append("pillow")

            if rec.category == "video" and self._ffprobe is not None:
                raw_ffprobe = self._ffprobe.probe(rec.abs_path)
                if raw_ffprobe:
                    used.append("ffprobe")

            width, height, duration, v_codec, a_codec, fps, orient = _parse_dimensions_and_streams(
                raw_exif, raw_ffprobe
            )
            gps_lat, gps_lon = _parse_gps_from_raw(raw_exif, raw_ffprobe)
            capture_date, date_source, date_confidence = resolve_capture_date(
                file_name=rec.file_name,
                raw_exif=raw_exif,
                raw_ffprobe=raw_ffprobe,
                ctime_ns=rec.ctime_ns,
                mtime_ns=rec.mtime_ns,
            )
            make, model, normalized_device, device_source = detect_device(
                rec.abs_path, raw_exif, raw_ffprobe
            )
            is_shot, shot_score, shot_signals = classify_screenshot(
                Path(rec.abs_path),
                category=rec.category,
                width=width,
                height=height,
                raw_exif=raw_exif,
                threshold=self._screenshot_threshold,
            )

            # Trim bloated binary/SourceFile keys before storing JSON in SQLite.
            slim_exif = {
                k: v
                for k, v in raw_exif.items()
                if k != "SourceFile" and not (isinstance(v, str) and len(v) > 512)
            }

            results[rec.abs_path] = MetadataRecord(
                capture_date=capture_date,
                date_source=date_source,
                date_confidence=date_confidence,
                camera_make=make,
                camera_model=model,
                normalized_device=normalized_device,
                device_source=device_source,
                width=width,
                height=height,
                duration_sec=duration,
                video_codec=v_codec,
                audio_codec=a_codec,
                frame_rate=fps,
                gps_lat=gps_lat,
                gps_lon=gps_lon,
                orientation=orient,
                is_screenshot=is_shot,
                screenshot_score=shot_score,
                screenshot_signals=shot_signals,
                raw_exif=slim_exif,
                raw_ffprobe=raw_ffprobe,
                extractor_used="+".join(used) if used else "filename_fs",
            )
        return results

    def write_destination_metadata_ex(
        self,
        destination_path: Path,
        metadata: MetadataRecord | None,
        enrichment: EnrichmentResult | None = None,
        *,
        embed_tags: bool = False,
        original_filename: str = "",
        write_sidecar: bool = True,
    ) -> tuple[bool, Path | None, bool]:
        """Write XMP ``PreservedFileName`` + metadata strictly on destination copies.

        Falls back to writing an XMP sidecar if embedded write is requested while ExifTool
        is unavailable or fails.

        Returns:
            Tuple ``(xmp_written, sidecar_path_or_none, modified_media_bytes)``.
        """
        written = False
        sidecar_path: Path | None = None
        modified_bytes = False

        if embed_tags and self._exiftool is not None:
            tags: dict[str, str | list[str]] = {}
            if original_filename:
                tags["XMP-xmpMM:PreservedFileName"] = original_filename
            if enrichment is not None:
                if enrichment.caption:
                    tags["XMP:Description"] = enrichment.caption
                if enrichment.tags:
                    tags["XMP:Subject"] = list(enrichment.tags)
            if tags and self._exiftool.write_xmp_tags(destination_path, tags):
                written = True
                modified_bytes = True

        # Always emit sidecar when explicitly requested, or as fallback if embed failed/unavailable.
        if write_sidecar or (embed_tags and not written):
            try:
                sidecar_path = write_xmp_sidecar(
                    destination_path,
                    metadata,
                    enrichment,
                    original_filename=original_filename,
                )
                written = True
            except OSError as exc:
                logger.warning("Failed to write XMP sidecar for %s: %s", destination_path, exc)

        return written, sidecar_path, modified_bytes

    def close(self) -> None:
        if self._exiftool is not None:
            self._exiftool.close()


def _parse_dimensions_and_streams(
    raw_exif: dict[str, Any],
    raw_ffprobe: dict[str, Any],
) -> tuple[int | None, int | None, float | None, str | None, str | None, float | None, str | None]:
    width = _lookup_int(raw_exif, "ImageWidth", "EXIF:ImageWidth", "File:ImageWidth", "QuickTime:ImageWidth")
    height = _lookup_int(raw_exif, "ImageHeight", "EXIF:ImageHeight", "File:ImageHeight", "QuickTime:ImageHeight")
    duration = _lookup_float(raw_exif, "Duration", "QuickTime:Duration", "Composite:Duration")
    orient_raw = raw_exif.get("Orientation") or raw_exif.get("EXIF:Orientation")
    orient = str(orient_raw) if orient_raw is not None else None
    v_codec: str | None = None
    a_codec: str | None = None
    fps: float | None = None

    if raw_ffprobe:
        fmt = raw_ffprobe.get("format") or {}
        if fmt.get("duration"):
            with contextlib.suppress(TypeError, ValueError):
                duration = round(float(fmt["duration"]), 3)
        for stream in raw_ffprobe.get("streams") or []:
            codec_type = stream.get("codec_type")
            if codec_type == "video" and v_codec is None:
                v_codec = stream.get("codec_name")
                if stream.get("width"):
                    width = int(stream["width"])
                if stream.get("height"):
                    height = int(stream["height"])
                fps = _parse_frame_rate(stream.get("avg_frame_rate") or stream.get("r_frame_rate"))
            elif codec_type == "audio" and a_codec is None:
                a_codec = stream.get("codec_name")

    return width, height, duration, v_codec, a_codec, fps, orient
