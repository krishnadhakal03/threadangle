"""
worldcup/config.py — shared settings for the World Cup pipeline.

Rebuilt in Issue #122 (the original was never committed). Every name here is
imported somewhere in worldcup/ — do not rename without grepping first:
    OUTPUT_DIR, CACHE_DIR, FPS, SHORT_RES, LONG_RES, FONTS, WC_THEME, WC_THEME_RGB
"""
from __future__ import annotations

import os
from pathlib import Path

# ── Paths ───────────────────────────────────────────────────────────────────────
WC_ROOT   = Path(__file__).resolve().parent          # .../threadangle/worldcup
REPO_ROOT = WC_ROOT.parent                            # .../threadangle

OUTPUT_DIR = Path(os.getenv("WC_OUTPUT_DIR", WC_ROOT / "output"))
CACHE_DIR  = Path(os.getenv("WC_CACHE_DIR",  WC_ROOT / "cache"))
ASSETS_DIR = WC_ROOT / "assets"
for _d in (OUTPUT_DIR, CACHE_DIR):
    _d.mkdir(parents=True, exist_ok=True)

# ── Environment (.env) ──────────────────────────────────────────────────────────
# Keys live in backend/.env (ELEVENLABS_API_KEY, PEXELS_API_KEY, PIXABAY_API_KEY…).
# Never override variables already set in the shell.
try:
    from dotenv import load_dotenv
    for _env in (REPO_ROOT / "backend" / ".env", REPO_ROOT / ".env"):
        if _env.exists():
            load_dotenv(_env, override=False)
except ImportError:  # python-dotenv not installed — rely on the shell env
    pass

# ── Video ───────────────────────────────────────────────────────────────────────
FPS       = 30
SHORT_RES = (1080, 1920)   # 9:16 Shorts
LONG_RES  = (1920, 1080)   # 16:9 long-form

# ── Fonts (first existing file wins: Windows → Linux) ───────────────────────────
_WIN_FONTS = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
_FONT_CANDIDATES: dict[str, list[Path]] = {
    "regular": [_WIN_FONTS / "segoeui.ttf",  _WIN_FONTS / "arial.ttf",
                Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")],
    "bold":    [_WIN_FONTS / "segoeuib.ttf", _WIN_FONTS / "arialbd.ttf",
                Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")],
    "light":   [_WIN_FONTS / "segoeuil.ttf", _WIN_FONTS / "arial.ttf",
                Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")],
}
def _exists(p: Path) -> bool:
    try:
        return p.is_file()
    except OSError:          # e.g. Windows path probed from Linux
        return False


FONTS: dict[str, str] = {
    variant: next((str(p) for p in paths if _exists(p)), "")
    for variant, paths in _FONT_CANDIDATES.items()
}

# ── Default (non-country) theme — dark background + gold accent ────────────────
WC_THEME: dict = {
    "background":  "#0A0C14",
    "background2": "#05060A",
    "gold":        "#D4AF37",
    "text":        "#FFFFFF",
    "label":       "#AAAAAA",
    "card_radius": 24,
}


def _hex_to_rgb(h: str) -> tuple[int, int, int]:
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]


WC_THEME_RGB: dict[str, tuple[int, int, int]] = {
    k: _hex_to_rgb(v) for k, v in WC_THEME.items() if isinstance(v, str) and v.startswith("#")
}
