"""Shared pytest fixtures and synthetic media factories."""

from __future__ import annotations

import os
from pathlib import Path

import piexif
from blake3 import blake3
from PIL import Image, ImageDraw


def make_test_image(
    path: Path,
    *,
    size: tuple[int, int] = (400, 300),
    color: tuple[int, int, int] = (40, 110, 190),
    pattern: str = "stripes",
    fmt: str = "JPEG",
    exif_dt: str | None = None,
    make: str | None = None,
    model: str | None = None,
    with_camera_exposure: bool = False,
) -> Path:
    """Create a synthetic image file with optional EXIF metadata for isolated testing."""
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", size, color)
    draw = ImageDraw.Draw(img)
    if pattern == "stripes":
        for x in range(0, size[0], 40):
            draw.rectangle([x, 0, x + 18, size[1]], fill=(min(255, color[0] + 60), color[1], max(0, color[2] - 40)))
        draw.ellipse([size[0] // 4, size[1] // 4, (3 * size[0]) // 4, (3 * size[1]) // 4], fill=(240, 220, 80))
    elif pattern == "checker":
        step = 32
        for y in range(0, size[1], step):
            for x in range(0, size[0], step):
                if ((x // step) + (y // step)) % 2 == 0:
                    draw.rectangle([x, y, x + step, y + step], fill=(250, 250, 250))
    elif pattern == "gradient":
        draw.rectangle([0, 0, size[0], size[1] // 2], fill=(60, 140, 230))
        draw.rectangle([0, size[1] // 2, size[0], size[1]], fill=(40, 120, 60))
        draw.ellipse([size[0] // 8, size[1] // 8, size[0] // 3, size[1] // 2], fill=(255, 220, 90))
        draw.polygon([(size[0] // 2, size[1] // 2), (size[0] * 3 // 4, size[1] // 4), (size[0], size[1] // 2)], fill=(90, 95, 110))

    save_kwargs: dict[str, object] = {}
    if fmt.upper() == "JPEG" and any((exif_dt, make, model, with_camera_exposure)):
        zeroth: dict[int, object] = {}
        exif: dict[int, object] = {}
        if make:
            zeroth[piexif.ImageIFD.Make] = make.encode("utf-8")
        if model:
            zeroth[piexif.ImageIFD.Model] = model.encode("utf-8")
        if exif_dt:
            exif[piexif.ExifIFD.DateTimeOriginal] = exif_dt.encode("utf-8")
        if with_camera_exposure:
            exif[piexif.ExifIFD.ExposureTime] = (1, 125)
            exif[piexif.ExifIFD.FNumber] = (28, 10)
            exif[piexif.ExifIFD.ISOSpeedRatings] = 100
        save_kwargs["exif"] = piexif.dump({"0th": zeroth, "Exif": exif})
    if fmt.upper() == "JPEG":
        save_kwargs["quality"] = 92

    img.save(path, format=fmt, **save_kwargs)
    return path


def snapshot_tree(root: Path) -> dict[str, tuple[int, int, str]]:
    """Capture ``{rel_path: (file_size, mtime_ns, blake3_hex)}`` for read-only verification."""
    snap: dict[str, tuple[int, int, str]] = {}
    for dirpath, _, filenames in os.walk(root):
        for name in filenames:
            full = Path(dirpath) / name
            rel = str(full.relative_to(root))
            st = full.stat()
            digest = blake3(full.read_bytes()).hexdigest()
            snap[rel] = (st.st_size, st.st_mtime_ns, digest)
    return snap
