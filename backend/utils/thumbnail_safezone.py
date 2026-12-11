"""Shorts safe-zone check for 16:9 (1280x720) thumbnails — issue #144.

YouTube's Shorts shelf center-crops a 16:9 thumbnail to portrait, and TV
apps overscan ~5% on every side. All thumbnail TEXT must therefore sit
inside the center 400px band (x 440-840) with 90px clearance top/bottom.

Mechanism: pixel-based (no OCR, no model calls, deterministic). Text is
found as bright-white / saturated-yellow pixels sitting next to near-black
(the stroke / panel every composed thumbnail uses), grouped into glyph-
sized blobs. The same pixel mask drives the 9:16 center-crop and 5%
overscan previews.
"""
from __future__ import annotations

from pathlib import Path

THUMB_W, THUMB_H = 1280, 720
BAND_X0, BAND_X1 = 440, 840          # center 400px band
CLEAR_Y = 90                         # clearance top and bottom
CROP_916_X0, CROP_916_X1 = 437, 842  # 9:16 center crop of 1280x720 (405px)
OVERSCAN_X, OVERSCAN_Y = 64, 36      # 5% each side

BBox = tuple[int, int, int, int]     # x0, y0, x1, y1 (x1/y1 exclusive)


def bbox_violations(bboxes: list[BBox]) -> list[str]:
    """Pure rule: why each text bbox is outside the safe zone."""
    out: list[str] = []
    for x0, y0, x1, y1 in bboxes:
        if x0 < BAND_X0 or x1 > BAND_X1:
            out.append(f"text x {x0}-{x1} leaves center band {BAND_X0}-{BAND_X1}")
        if y0 < CLEAR_Y or y1 > THUMB_H - CLEAR_Y:
            out.append(
                f"text y {y0}-{y1} within {CLEAR_Y}px of top/bottom "
                f"(safe y {CLEAR_Y}-{THUMB_H - CLEAR_Y})"
            )
    return out


def detect_text_bboxes(image) -> list[BBox]:
    """Glyph-sized text blobs of a PIL image, in 1280x720 coordinates."""
    import cv2
    import numpy as np

    im = image.convert("RGB").resize((THUMB_W, THUMB_H))
    a = np.asarray(im).astype(int)
    r, g, b = a[..., 0], a[..., 1], a[..., 2]
    yellow = (r > 200) & (g > 160) & (b < 110)
    white = (r > 235) & (g > 235) & (b > 235)
    dark = ((r < 50) & (g < 50) & (b < 50)).astype(np.uint8)
    near_dark = cv2.dilate(dark, np.ones((9, 9), np.uint8))
    mask = ((yellow | white).astype(np.uint8)) & near_dark
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    n, _, stats, _ = cv2.connectedComponentsWithStats(mask)
    boxes: list[BBox] = []
    for x, y, w, h, area in stats[1:]:
        if area >= 150 and h >= 20:
            boxes.append((int(x), int(y), int(x + w), int(y + h)))
    return boxes


def check_thumbnail_safezone(
    thumbnail_path: str | Path,
    preview_dir: str | Path | None = None,
) -> dict:
    """Run the safe-zone rule + 9:16 crop + 5% overscan previews.

    Returns ``{"passed", "text_found", "violations", "bbox", "checks",
    "previews"}``. If ``preview_dir`` is given the two preview images are
    written there (``thumb_916.jpg``, ``thumb_overscan.jpg``).
    """
    from PIL import Image

    im = Image.open(thumbnail_path).convert("RGB").resize((THUMB_W, THUMB_H))
    boxes = detect_text_bboxes(im)
    violations = bbox_violations(boxes)

    union = None
    if boxes:
        union = (
            min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes),
        )
    crop_ok = union is None or (union[0] > CROP_916_X0 and union[2] < CROP_916_X1)
    overscan_ok = union is None or (
        union[0] >= OVERSCAN_X and union[2] <= THUMB_W - OVERSCAN_X
        and union[1] >= OVERSCAN_Y and union[3] <= THUMB_H - OVERSCAN_Y
    )
    if not crop_ok:
        violations.append("text is clipped by the 9:16 center-crop preview")
    if not overscan_ok:
        violations.append("text is clipped by the 5% overscan preview")

    previews: dict[str, str] = {}
    if preview_dir:
        d = Path(preview_dir)
        d.mkdir(parents=True, exist_ok=True)
        p916 = d / "thumb_916.jpg"
        pov = d / "thumb_overscan.jpg"
        im.crop((CROP_916_X0, 0, CROP_916_X1, THUMB_H)).save(p916, quality=90)
        im.crop((OVERSCAN_X, OVERSCAN_Y, THUMB_W - OVERSCAN_X, THUMB_H - OVERSCAN_Y)).save(pov, quality=90)
        previews = {"center_crop_9x16": str(p916), "overscan_5pct": str(pov)}

    return {
        "passed": not violations,
        "text_found": bool(boxes),
        "violations": sorted(set(violations)),
        "bbox": list(union) if union else None,
        "checks": {"center_band": not bbox_violations(boxes), "crop_9x16": crop_ok, "overscan_5pct": overscan_ok},
        "previews": previews,
    }
