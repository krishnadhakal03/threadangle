import base64
import os
from pathlib import Path
from typing import Dict

from utils.openai_client import image_generate


THUMB_DIR = Path(__file__).resolve().parents[1] / "generated_videos" / "thumbnails"
THUMB_DIR.mkdir(parents=True, exist_ok=True)


def build_thumbnail_prompt(topic: str, niche: str) -> str:
    return (
        "High-contrast YouTube thumbnail, emotional trigger, bold 3-5 word text, "
        "sharp subject, dramatic lighting, viral style. "
        f"Topic: {topic}. Niche: {niche}."
    )


def generate_free_thumbnail(
    topic: str,
    niche: str = "general",
    bg_image: str | None = None,
) -> Dict[str, str]:
    """
    Zero-cost YouTube thumbnail composer (Pillow only).

    1280x720: dark gradient (or a dimmed video frame), bold 3-6 word
    headline with stroke, red accent bar. Good enough for drafts and
    free-tier users; the AI model stays available as a premium option.
    """
    from PIL import Image, ImageDraw, ImageFont, ImageFilter

    W, H = 1280, 720
    if bg_image and Path(bg_image).exists():
        bg = Image.open(bg_image).convert("RGB").resize((W, H))
        bg = bg.filter(ImageFilter.GaussianBlur(6))
        # Dim it so text pops
        dim = Image.new("RGB", (W, H), (8, 10, 18))
        bg = Image.blend(bg, dim, 0.55)
    else:
        bg = Image.new("RGB", (W, H), (10, 12, 20))
        draw_bg = ImageDraw.Draw(bg)
        # Vertical gradient navy -> near-black
        for y in range(H):
            t = y / H
            draw_bg.line(
                [(0, y), (W, y)],
                fill=(int(16 + 8 * t), int(22 + 10 * t), int(44 + 14 * t)),
            )
        # Red accent bar, left side
        draw_bg.rectangle([0, 0, 26, H], fill=(225, 29, 72))

    draw = ImageDraw.Draw(bg)

    def _font(size: int):
        for path in (
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
        ):
            if Path(path).exists():
                return ImageFont.truetype(path, size)
        return ImageFont.load_default()

    # Headline: first ~6 words, uppercased
    words = (topic or "New Video").strip().split()
    headline = " ".join(words[:6]).upper()
    # Wrap to max 2 lines
    lines: list[str] = []
    current = ""
    for w in headline.split():
        trial = f"{current} {w}".strip()
        if draw.textlength(trial, font=_font(120)) > W - 160:
            lines.append(current)
            current = w
        else:
            current = trial
    if current:
        lines.append(current)
    lines = lines[:2]

    y = H // 2 - (len(lines) * 150) // 2
    for line in lines:
        font = _font(120)
        tw = draw.textlength(line, font=font)
        x = (W - tw) / 2
        # Stroke = draw text multiple times offset in dark color
        for ox, oy in [(-4, 0), (4, 0), (0, -4), (0, 4), (-3, -3), (3, 3)]:
            draw.text((x + ox, y + oy), line, font=font, fill=(0, 0, 0))
        draw.text((x, y), line, font=font, fill=(255, 255, 255))
        y += 150

    # Niche tag, bottom-left
    tag = (niche or "general").upper()[:24]
    tag_font = _font(44)
    draw.text((70, H - 110), tag, font=tag_font, fill=(250, 204, 21))

    filename = f"thumb_free_{abs(hash(topic + niche))}.png"
    out_path = THUMB_DIR / filename
    bg.save(out_path, "PNG")
    return {
        "thumbnail_path": str(out_path),
        "thumbnail_url": f"/api/generate/thumbnail/download/{filename}",
        "prompt": f"free-composer: {headline}",
        "provider": "free",
    }


def extract_video_frame(video_path: str, out_path: str, at_fraction: float = 0.35) -> str:
    """Save one real frame of the video (same frame choice as render_thumbnail)."""
    from moviepy.editor import VideoFileClip
    from PIL import Image

    clip = VideoFileClip(str(video_path))
    try:
        t = min(max(0.0, clip.duration * at_fraction), max(0.0, clip.duration - 0.1))
        Image.fromarray(clip.get_frame(t)).save(out_path, "JPEG", quality=92)
    finally:
        clip.close()
    return out_path


def compose_safezone_thumbnail(
    frame: str | Path,
    text: str,
    out_path: str | Path,
) -> str:
    """Real-frame, Shorts-safe 1280x720 thumbnail (issue #144 default).

    Center-crops a REAL video frame to 16:9, dims it, and stacks the words
    of ``text`` (the video's own topic/hook) inside the center 400px band
    with 90px top/bottom clearance, on a dark panel for legibility.
    """
    from PIL import Image, ImageDraw, ImageEnhance, ImageFont
    from utils.thumbnail_safezone import BAND_X0, BAND_X1, CLEAR_Y, THUMB_H, THUMB_W

    im = Image.open(frame).convert("RGB")
    w, h = im.size
    target_h = min(h, int(w * 9 / 16))
    top = (h - target_h) // 2
    im = im.crop((0, top, w, top + target_h)).resize((THUMB_W, THUMB_H), Image.LANCZOS)
    im = ImageEnhance.Brightness(im).enhance(0.78)

    def font(size: int):
        for path in (
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
            "C:/Windows/Fonts/impact.ttf",
            "C:/Windows/Fonts/arialbd.ttf",
        ):
            if Path(path).exists():
                return ImageFont.truetype(path, size)
        return ImageFont.load_default()

    words = (text or "").upper().split()[:6] or ["WATCH", "THIS"]
    # Stack: one word per line, headline lines in yellow, trailing line(s) white.
    lines = words if len(words) <= 3 else [" ".join(words[:2]), " ".join(words[2:4]), " ".join(words[4:])]
    lines = [ln for ln in lines if ln]

    inner_w = (BAND_X1 - BAND_X0) - 60       # text stays well inside the band
    max_h = (THUMB_H - 2 * CLEAR_Y) - 50     # and inside vertical clearance
    size = 150
    while size > 24:
        fonts = [font(size)] * len(lines)
        ws = [f.getlength(ln) for f, ln in zip(fonts, lines)]
        total_h = int(size * 1.2 * len(lines))
        if max(ws) <= inner_w and total_h <= max_h:
            break
        size -= 2
    f = font(size)
    line_h = int(size * 1.2)
    total_h = line_h * len(lines)
    y = (THUMB_H - total_h) // 2

    d = ImageDraw.Draw(im, "RGBA")
    d.rounded_rectangle(
        [BAND_X0 - 4, CLEAR_Y + 4, BAND_X1 + 4 - 8, THUMB_H - CLEAR_Y - 4],
        radius=26, fill=(0, 0, 0, 170),
    )
    for i, ln in enumerate(lines):
        tw = f.getlength(ln)
        x = THUMB_W / 2 - tw / 2
        colour = (255, 210, 31) if i == 0 else (255, 255, 255)
        for ox, oy in [(-4, 0), (4, 0), (0, -4), (0, 4), (-3, -3), (3, 3), (-3, 3), (3, -3)]:
            d.text((x + ox, y + oy), ln, font=f, fill=(0, 0, 0, 255))
        d.text((x, y), ln, font=f, fill=colour)
        y += line_h

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    im.save(out_path, "JPEG", quality=92)
    return str(out_path)


def generate_thumbnail(topic: str, niche: str, model: str = "free") -> Dict[str, str]:
    """
    Thumbnail entry point. Default is the free Pillow composer (zero cost).
    Pass model="gpt-image-1" (or another image model) for the paid AI version.
    """
    if not topic:
        raise ValueError("Topic is required for thumbnail generation.")

    if (model or "free").lower() in ("free", "pillow", "none"):
        return generate_free_thumbnail(topic, niche)

    prompt = build_thumbnail_prompt(topic, niche)
    image_b64 = image_generate(prompt=prompt, model=model, size="1024x1024")

    raw = base64.b64decode(image_b64)
    filename = f"thumb_{abs(hash(prompt))}.png"
    out_path = THUMB_DIR / filename
    out_path.write_bytes(raw)

    return {
        "thumbnail_path": str(out_path),
        "thumbnail_url": f"/api/generate/thumbnail/download/{filename}",
        "prompt": prompt,
        "provider": model,
    }
