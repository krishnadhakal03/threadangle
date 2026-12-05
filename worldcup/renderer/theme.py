"""
worldcup/renderer/theme.py — per-country colour themes.

Rebuilt in Issue #122. get_country_theme(team) returns RGB tuples:
    accent, gradient_top, gradient_bottom, text, label
Backgrounds stay dark (the dark-background fix); only the accent carries the
national colour, chosen to stay readable on near-black.
"""
from __future__ import annotations

from worldcup.config import WC_THEME_RGB

RGB = tuple[int, int, int]

# Accent = the brightest readable national colour on a dark card.
_ACCENTS: dict[str, RGB] = {
    "brazil": (254, 221, 0),        "germany": (221, 0, 0),
    "italy": (0, 140, 255),         "argentina": (117, 170, 219),
    "france": (60, 110, 255),       "uruguay": (85, 160, 230),
    "england": (207, 20, 43),       "spain": (241, 191, 0),
    "netherlands": (255, 120, 0),   "portugal": (220, 30, 40),
    "croatia": (230, 30, 40),       "belgium": (253, 218, 36),
    "morocco": (210, 30, 45),       "japan": (40, 90, 220),
    "usa": (191, 10, 48),           "mexico": (0, 160, 90),
    "colombia": (252, 209, 22),     "canada": (230, 30, 40),
    "ecuador": (255, 221, 0),       "senegal": (0, 160, 80),
    "south korea": (205, 46, 58),   "australia": (255, 205, 0),
    "switzerland": (230, 30, 40),   "serbia": (200, 50, 60),
    "ghana": (252, 209, 22),        "chile": (215, 40, 50),
    "iran": (35, 160, 70),          "scotland": (90, 140, 230),
    "haiti": (60, 100, 230),        "paraguay": (215, 40, 50),
    "turkey": (227, 10, 23),        "ivory coast": (255, 130, 0),
    "sweden": (254, 204, 0),        "tunisia": (231, 0, 19),
    "egypt": (206, 17, 38),         "new zealand": (220, 220, 220),
    "cape verde": (60, 100, 230),   "saudi arabia": (0, 160, 80),
    "iraq": (0, 150, 70),           "norway": (220, 30, 50),
    "algeria": (0, 160, 80),        "austria": (237, 41, 57),
    "jordan": (206, 17, 38),        "dr congo": (0, 127, 255),
    "uzbekistan": (30, 180, 230),   "panama": (218, 18, 26),
    "south africa": (255, 184, 28), "czech republic": (215, 20, 26),
    "bosnia and herzegovina": (254, 203, 0), "qatar": (170, 30, 70),
    "curacao": (249, 232, 20),
}

_ALIASES = {
    "united states": "usa", "us": "usa", "united states of america": "usa",
    "korea republic": "south korea", "korea": "south korea",
    "côte d'ivoire": "ivory coast", "cote d'ivoire": "ivory coast",
    "czechia": "czech republic", "türkiye": "turkey", "turkiye": "turkey",
    "ir iran": "iran", "bosnia": "bosnia and herzegovina",
    "congo dr": "dr congo", "curaçao": "curacao", "cabo verde": "cape verde",
}

_BASE_TOP: RGB = WC_THEME_RGB["background"]
_BASE_BOT: RGB = WC_THEME_RGB["background2"]


def _mix(a: RGB, b: RGB, t: float) -> RGB:
    return tuple(int(round(a[i] + (b[i] - a[i]) * t)) for i in range(3))  # type: ignore[return-value]


def normalize_team(team: str) -> str:
    key = team.strip().lower().replace("_", " ")
    return _ALIASES.get(key, key)


def get_country_theme(team: str) -> dict[str, RGB]:
    accent = _ACCENTS.get(normalize_team(team), WC_THEME_RGB["gold"])
    return {
        "accent":          accent,
        "gradient_top":    _mix(_BASE_TOP, accent, 0.14),   # faint national tint
        "gradient_bottom": _BASE_BOT,
        "text":            WC_THEME_RGB["text"],
        "label":           WC_THEME_RGB["label"],
    }
