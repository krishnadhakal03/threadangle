
import contextlib
import os
import re
import uuid
import asyncio
import math
import hashlib
import shutil
import time as _time_mod
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Dict, Tuple

import httpx
from moviepy.editor import VideoFileClip, concatenate_videoclips, vfx
from dotenv import load_dotenv

try:
    from PIL import Image
    if not hasattr(Image, "ANTIALIAS") and hasattr(Image, "Resampling"):
        Image.ANTIALIAS = Image.Resampling.LANCZOS
except Exception:
    pass

# --- AI video import ---
from .ai_video import fetch_runwayml_clip
from .runwayml_client import RunwayMLQuotaError, runway_credits_for
from .video_encoder import get_encoder  # Phase 3, Gate 4: NVENC / libx264


BASE_DIR = Path(__file__).resolve().parents[1]
load_dotenv(BASE_DIR / ".env")
ASSETS_DIR = BASE_DIR / "generated_videos"
RAW_DIR = ASSETS_DIR / "raw"
TEMP_DIR = ASSETS_DIR / "temp"
CACHE_DIR = ASSETS_DIR / "cache"


def _env_float(name: str, default) -> float:
    """Read a float env var; blank/whitespace/unparseable values fall back to default."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return float(default)
    try:
        return float(raw)
    except ValueError:
        return float(default)


def _env_int(name: str, default) -> int:
    """Read an int env var; blank/whitespace/unparseable values fall back to default."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return int(default)
    try:
        return int(raw)
    except ValueError:
        return int(default)


FAST_TARGET_W = _env_int("VIDEO_TARGET_W", "1080")
FAST_TARGET_H = _env_int("VIDEO_TARGET_H", "1920")
FAST_DISABLE_EFFECTS = os.getenv("VIDEO_DISABLE_EFFECTS", "0") == "1"

STOPWORDS = {
    "this", "that", "with", "from", "your", "have", "will", "just", "into", "when", "what",
    "where", "about", "more", "than", "then", "they", "them", "their", "were", "while", "only",
    "and", "for", "the", "are", "you", "our", "out", "can", "how", "why", "has", "had",
    "get", "got", "its", "it", "his", "her", "she", "him", "who", "which", "also", "very",
    # Common script filler that makes poor stock-search keywords
    "every", "each", "some", "most", "many", "much", "such", "both", "even", "same",
    "here", "there", "over", "under", "make", "made", "take", "need", "want", "know",
    "call", "like", "look", "tell", "give", "come", "think", "back", "down", "year",
    "visual", "scene", "video", "content", "watch", "find", "follow", "next", "last",
}

_PLANNING_TEXT_MARKERS = (
    "showing",
    "animation",
    "montage",
    "screen recording",
    "text appears",
)


def looks_like_planning_text(text: str) -> bool:
    sample = _clean_text(text).lower()
    if not sample:
        return False
    return any(marker in sample for marker in _PLANNING_TEXT_MARKERS)

# Maps common script words → stock-footage search phrases.
# When a raw keyword matches, its phrase replaces it in the search query,
# giving Pexels / Pixabay far better context than the literal script word.
_VISUAL_KEYWORD_MAP: dict = {
    # ── Finance ────────────────────────────────────────────────────────────
    "money":        "cash money wallet dollar",
    "saving":       "savings piggy bank coins",
    "savings":      "savings coins bank jar",
    "save":         "savings bank coins",
    "spend":        "shopping payment checkout",
    "spending":     "shopping credit card payment",
    "waste":        "money trash overspending",
    "wasting":      "money waste overspending",
    "budget":       "budget finance calculator expenses",
    "finance":      "finance wallet money planning",
    "financial":    "financial planning documents",
    "invest":       "investment growth chart profit",
    "investing":    "investment stock market growth",
    "wealth":       "luxury wealth success affluent",
    "rich":         "luxury lifestyle wealthy success",
    "income":       "salary income money earning",
    "salary":       "office professional paycheck salary",
    "debt":         "credit card bills debt papers",
    "bank":         "bank finance money vault",
    "credit":       "credit card payment checkout",
    "dollar":       "dollar bills cash money pile",
    "dollars":      "dollar bills cash money",
    "thousand":     "cash bills money stack",
    "bills":        "bills invoice money payment",
    "payment":      "payment card checkout transaction",
    "subscription": "phone app subscription service",
    "subscriptions":"phone apps payment monthly",
    "tax":          "tax documents paperwork calculator",
    "taxes":        "tax documents filing calculator",
    "profit":       "profit growth chart success",
    "expense":      "expenses receipt calculator finance",
    "expenses":     "expenses receipt finance budget",
    # ── Action / hook ──────────────────────────────────────────────────────
    "hack":         "productivity life hack solution",
    "hacks":        "life hacks tips solution",
    "simple":       "simple steps clean minimal",
    "stop":         "stop pause decision moment",
    "discover":     "discovery reveal insight moment",
    "secret":       "secret hidden reveal dramatic",
    "mistake":      "mistake failure problem stress",
    "mistakes":     "mistakes wrong problem failure",
    "change":       "transformation change success journey",
    "transform":    "transformation before after progress",
    "improve":      "improvement growth progress upward",
    "never":        "dramatic warning person",
    "reveal":       "dramatic reveal cinematic",
    "trick":        "tips tricks solution idea",
    "tricks":       "tips tricks smart idea",
    "strategy":     "strategy planning whiteboard charts",
    "system":       "system process workflow organised",
    "method":       "method process steps explained",
    # ── Productivity / work ────────────────────────────────────────────────
    "work":         "office desk laptop working",
    "working":      "person working computer desk",
    "productivity": "desk workspace focused laptop",
    "productive":   "focused work desk minimal",
    "workflow":     "workflow computer office professional",
    "business":     "business professional office meeting",
    "time":         "clock time management calendar",
    "schedule":     "calendar planning schedule agenda",
    "focus":        "focus concentration study person",
    "goal":         "goal achievement success writing",
    "goals":        "goal writing planning achievement",
    "plan":         "planning notebook calendar strategy",
    "habit":        "habit routine morning person",
    "habits":       "habits routine daily person",
    "morning":      "morning routine sunrise person",
    # ── Tech / AI ──────────────────────────────────────────────────────────
    "tool":         "computer software digital tool",
    "tools":        "digital tools software computer",
    "automate":     "automation computer technology",
    "automation":   "automation robot computer technology",
    "software":     "software coding computer screen",
    "phone":        "smartphone phone person using",
    "laptop":       "laptop computer workspace desk",
    "digital":      "digital product online store creator",
    "product":      "digital product mockup ecommerce",
    "products":     "digital products online storefront",
    "prompt":       "chatgpt prompt writing laptop",
    "prompts":      "digital prompt product storefront",
    "explainer":    "video editing timeline laptop",
    "editing":      "video editing timeline screen",
    "editor":       "video editor computer workstation",
    "timeline":     "editing timeline video software",
    "newsletter":   "newsletter dashboard subscriber growth",
    "subscriber":   "subscriber growth analytics dashboard",
    "subscribers":  "subscriber count growth analytics",
    "sponsor":      "brand partnership marketing meeting",
    "sponsors":     "creator sponsorship deal laptop",
    "sponsorship":  "brand sponsorship marketing workspace",
    "growth":       "growth chart analytics dashboard",
    "analytics":    "analytics dashboard metrics growth",
    "dashboard":    "dashboard metrics screen analytics",
    # ── Health / lifestyle ─────────────────────────────────────────────────
    "health":       "healthy lifestyle wellness person",
    "fitness":      "gym workout exercise fitness",
    "food":         "healthy food meal cooking",
    "people":       "people crowd lifestyle urban",
    "year":         "calendar year planning journal",
    "life":         "lifestyle person living city",
}

# ── Hook-specific query templates (Batch 2A) ────────────────────────────────
# For hook scenes: prioritize high-impact, emotional visuals that stop scrolling
_HOOK_QUERY_TEMPLATES = [
    "frustrated person laptop stressed work",
    "shocked surprised person reaction close up",
    "person overwhelmed bills money stress",
    "fast typing computer deadline pressure",
]

_HOOK_FILLER_WORDS = {
    "A", "AN", "THE", "THAT", "THIS", "THESE", "THOSE", "REALLY", "VERY", "JUST",
    "ACTUALLY", "LITERALLY", "SIMPLY", "BASICALLY", "KIND", "SORT", "RIGHT", "NOW",
    "WATCHING", "WATCH", "USING", "USE", "WAYS", "WAY", "METHOD", "METHODS",
    "IDEA", "IDEAS", "TUTORIAL", "TUTORIALS"  # removed only when tension phrase already carries topic
}
_HOOK_ACTION_WORDS = {
    "SELL", "BUILD", "CREATE", "START", "EDIT", "GROW", "MAKE", "LAUNCH", "WRITE",
    "UPLOAD", "DESIGN", "MONETIZE", "EARN", "MARKET", "SCALE",
}
_HOOK_RESULT_WORDS = {
    "RESULTS", "RESULT", "GROWTH", "REVENUE", "SALES", "SUBSCRIBERS", "METRICS",
    "DASHBOARD", "PROFIT", "MONEY", "EARNED", "EARNING", "INCOME",
}
_HOOK_CONTROL_WORDS = {
    "STOP", "DON'T", "WRONG", "MISTAKE", "FAIL", "FAILS", "MOST", "PEOPLE",
    "YOU'RE", "DOING", "YOUR", "WHY", "START",
}
_HOOK_OBJECT_FALLBACKS = {
    "digital_products": "digital product storefront",
    "prompt_products": "prompt product laptop",
    "explainer_videos": "video timeline editor",
    "small_business": "small business owner",
    "email_list": "email marketing dashboard",
    "sponsors": "sponsorship deal laptop",
    "growth_analytics": "analytics dashboard growth",
}

for d in (ASSETS_DIR, RAW_DIR, TEMP_DIR, CACHE_DIR):
    d.mkdir(parents=True, exist_ok=True)

# ── In-memory search-result cache (1-hour TTL) ────────────────────────────
# Keyed by query string; value is (expires_timestamp, download_url_or_None)
_pexels_search_cache: dict[str, tuple[float, str | None]] = {}
_pixabay_search_cache: dict[str, tuple[float, str | None]] = {}
_SEARCH_CACHE_TTL = 3600.0  # seconds


@dataclass
class ScriptParts:
    hook: str
    body: str
    cta: str


@dataclass
class ScenePlan:
    idx: int
    start: float
    end: float
    part: str
    source_text: str
    subtitle: str
    visual_description: str
    keywords: List[str]
    energy: str
    clip_url: Optional[str] = None
    clip_path: Optional[str] = None
    use_runway: bool = False
    credits_cost: float = 0.0
    allocation_reason: str = ""
    visual_score: int = 5           # 1-10 from visual_scoring.py
    runway_model: Optional[str] = None  # per-scene model override
    # Phase 3, Gate 5: the router's asset source for this scene
    # ("" when unknown — the legacy pipeline path). Generated
    # visuals (local-image / local-video) are exempt from the
    # non-stock cap (see _apply_scene_asset_strategy).
    asset_source: str = ""


def _clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


_SECTION_LABEL_RE = re.compile(r"\[(?:HOOK|BODY|CTA)\]", re.I)


def strip_script_labels(text: str) -> str:
    """Remove [HOOK]/[BODY]/[CTA] section labels from narration/caption text.

    Gate 6: the plan/preview script is stored WITH these markers (the
    script_seed is "[HOOK]\\n...\\n\\n[BODY]\\n..."), but they are
    structure for the planner, not words to speak. Two TTS sites used
    to feed the raw marked script to the voice, so the voice read
    "hook" aloud and Whisper captioned it. Apply this at every TTS /
    caption entry point (routes/generate.py script_text assignments,
    utils/caption_generator.generate_ass_from_scenes).

    Only standalone bracketed markers are removed (case-insensitive);
    the ordinary words hook/body/cta and any other bracketed text are
    left untouched. Whitespace is collapsed, so removing a marker never
    leaves double spaces or stray blank lines.
    """
    if not text:
        return ""
    return _clean_text(_SECTION_LABEL_RE.sub(" ", text))


def _timestamp_to_seconds(value: str) -> Optional[float]:
    raw = _clean_text(value)
    if not raw:
        return None
    parts = raw.split(":")
    try:
        if len(parts) == 2:
            minutes = int(parts[0])
            seconds = int(parts[1])
            return float(minutes * 60 + seconds)
        if len(parts) == 3:
            hours = int(parts[0])
            minutes = int(parts[1])
            seconds = int(parts[2])
            return float(hours * 3600 + minutes * 60 + seconds)
    except Exception:
        return None
    return None


def _extract_clip_url(text: str) -> Optional[str]:
    match = re.search(r"https?://\S+", text or "", re.I)
    if not match:
        return None
    return match.group(0).rstrip(").,;!?")


def _normalize_source_url(url: str) -> str:
    cleaned = _clean_text(url)
    pexels_match = re.search(r"pexels\.com/video/[^/]*-(\d+)", cleaned, re.I)
    if pexels_match:
        return f"https://www.pexels.com/video/{pexels_match.group(1)}/download/"
    return cleaned


def _subtitle_from_description(description: str) -> str:
    quoted = re.findall(r'"([^"\n]{2,})"', description or "")
    if quoted:
        joined = " → ".join([_clean_text(q) for q in quoted[:2]])
        return joined[:180]

    compact = _clean_text(re.sub(r"https?://\S+", "", description or ""))
    if len(compact) <= 180:
        return compact
    return compact[:177].rstrip() + "..."


def parse_clip_to_clip_structure(raw_script: str) -> List[ScenePlan]:
    text = (raw_script or "").strip()
    if not text:
        return []

    header_pattern = re.compile(
        r"^\s*Clip\s*(\d+)\s*[·\-–]\s*([0-9]{1,2}:[0-9]{2}(?::[0-9]{2})?)\s*[\-–]\s*([0-9]{1,2}:[0-9]{2}(?::[0-9]{2})?)\s*(?:\(([^)]*)\))?\s*$",
        re.I | re.M,
    )
    matches = list(header_pattern.finditer(text))
    if len(matches) < 2:
        return []

    scenes: List[ScenePlan] = []
    for i, match in enumerate(matches):
        idx = int(match.group(1))
        start_s = _timestamp_to_seconds(match.group(2))
        end_s = _timestamp_to_seconds(match.group(3))
        if start_s is None or end_s is None or end_s <= start_s:
            continue

        block_start = match.end()
        block_end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        block = _clean_text(text[block_start:block_end])

        part = "body"
        if i == 0:
            part = "hook"
        elif i == len(matches) - 1:
            part = "cta"

        subtitle = _subtitle_from_description(block)
        source_url = _extract_clip_url(block or "")
        visual = _clean_text(re.sub(r"https?://\S+", "", block or ""))
        if not visual:
            visual = "stock b-roll matching the scene context"

        scenes.append(
            ScenePlan(
                idx=idx,
                start=round(start_s, 2),
                end=round(end_s, 2),
                part=part,
                source_text=subtitle,
                subtitle=subtitle,
                visual_description=visual,
                keywords=_extract_keywords(visual, ["stadium", "crowd", "sports", "highlight"]),
                energy="urgency" if part == "hook" else ("confidence" if part == "cta" else "curiosity"),
                clip_url=_normalize_source_url(source_url) if source_url else None,
            )
        )

    scenes.sort(key=lambda item: (item.start, item.idx))
    return scenes


def scenes_from_rows(rows: List[Dict]) -> List[ScenePlan]:
    if not isinstance(rows, list):
        return []

    parsed: List[ScenePlan] = []
    for i, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            continue
        try:
            start = float(row.get("start", 0))
            end = float(row.get("end", 0))
        except Exception:
            continue
        if end <= start:
            continue

        # Guardrail: subtitle must represent spoken/narration text.
        # Never fall back to on_screen_text, which is display-only.
        #
        # Some legacy/alternate scene schemas (e.g. image-first) store spoken text as
        # `caption_text`/`description`. Accept those as subtitle sources, but still
        # never use `on_screen_text` as a subtitle fallback.
        caption_text_fallback = _clean_text(row.get("caption_text") or "")
        if caption_text_fallback and looks_like_planning_text(caption_text_fallback):
            print(
                f"[SCENE_TEXT_CHECK] scene={row.get('scene') or row.get('idx') or i} "
                "caption_text_rejected_as_planning=true"
            )
            caption_text_fallback = ""
        subtitle = _clean_text(
            row.get("subtitle")
            or row.get("source_text")
            or caption_text_fallback
            or ""
        )
        on_screen_text = _clean_text(row.get("on_screen_text") or subtitle)
        visual = _clean_text(row.get("visual_description") or subtitle or "stock b-roll matching scene")
        keywords = row.get("keywords") if isinstance(row.get("keywords"), list) else _extract_keywords(visual, ["sports", "stadium"])
        part = _clean_text(row.get("part") or "body").lower() or "body"
        clip_url = row.get("clip_url") or row.get("source_url")

        scene_obj = ScenePlan(
            idx=int(row.get("scene") or row.get("idx") or i),
            start=round(start, 2),
            end=round(end, 2),
            part=part if part in {"hook", "body", "cta"} else "body",
            source_text=subtitle,
            subtitle=subtitle,
            visual_description=visual,
            keywords=[str(k) for k in keywords][:6],
            energy=_clean_text(row.get("energy") or ("confidence" if part == "cta" else ("urgency" if part == "hook" else "curiosity"))),
            clip_url=_normalize_source_url(str(clip_url)) if clip_url else None,
        )
        # Sidecar field for display-only text.
        setattr(scene_obj, "on_screen_text", on_screen_text)
        # Verification log: ensure narration (subtitle) is not contaminated by planning (visual_description).
        sub_preview = (subtitle or "")[:220].replace('"', '\\"')
        on_screen_preview = (on_screen_text or "")[:220].replace('"', '\\"')
        vis_preview = (visual or "")[:260].replace('"', '\\"')
        print(
            f"[SCENE_TEXT_CHECK] scene={scene_obj.idx} "
            f"subtitle=\"{sub_preview}\" "
            f"on_screen_text=\"{on_screen_preview}\" "
            f"visual_description=\"{vis_preview}\""
        )

        parsed.append(scene_obj)

    parsed.sort(key=lambda item: (item.start, item.idx))

    # Role propagation fix: assign role_label deterministically for caption/retention layers.
    # hook -> hook, cta -> cta
    # body beats: 1 => payoff_2, 2 => payoff_1/payoff_3, else first/middle/last
    body_indices = [i for i, s in enumerate(parsed) if (s.part or "") == "body"]
    n = len(body_indices)
    body_roles: list[str] = []
    if n == 1:
        body_roles = ["payoff_2"]
    elif n == 2:
        body_roles = ["payoff_1", "payoff_3"]
    elif n > 2:
        body_roles = ["payoff_1"] + ["payoff_2"] * (n - 2) + ["payoff_3"]

    bi = 0
    for s in parsed:
        role = "hook" if s.part == "hook" else "cta" if s.part == "cta" else ""
        if s.part == "body" and bi < len(body_roles):
            role = body_roles[bi]
            bi += 1
        setattr(s, "role_label", role or "payoff_2")
        try:
            d = float(s.end) - float(s.start)
        except Exception:
            d = 0.0
        print(f"[RETENTION] scene={s.idx} role={getattr(s, 'role_label', '')} start={s.start:.2f} end={s.end:.2f} duration={d:.2f}")

    return parsed


def parse_script(full_script: str, hook: Optional[str] = None, body: Optional[str] = None, cta: Optional[str] = None) -> ScriptParts:
    if hook and body and cta:
        return ScriptParts(_clean_text(hook), _clean_text(body), _clean_text(cta))

    script = (full_script or "").strip()
    marker = re.search(r"\[HOOK\](.*?)\[BODY\](.*?)\[CTA\](.*)", script, re.S | re.I)
    if marker:
        return ScriptParts(
            hook=_clean_text(marker.group(1)),
            body=_clean_text(marker.group(2)),
            cta=_clean_text(marker.group(3)),
        )

    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", script) if s.strip()]
    if len(sentences) <= 2:
        return ScriptParts(
            hook=_clean_text(sentences[0] if sentences else script),
            body=_clean_text(" ".join(sentences[1:]) if len(sentences) > 1 else ""),
            cta=_clean_text(cta or "Follow for more."),
        )

    return ScriptParts(
        hook=_clean_text(sentences[0]),
        body=_clean_text(" ".join(sentences[1:-1])),
        cta=_clean_text(sentences[-1]),
    )


def _extract_keywords(text: str, fallback: List[str]) -> List[str]:
    tokens = re.findall(r"[a-zA-Z]{4,}", (text or "").lower())
    unique = []
    for token in tokens:
        if token in STOPWORDS:
            continue
        if token not in unique:
            unique.append(token)
    return (unique[:5] or fallback)


def _semantic_tokens(text: str) -> set[str]:
    return {
        t for t in re.findall(r"[a-zA-Z]{4,}", (text or "").lower())
        if t not in STOPWORDS
    }


def _extract_meaningful_words(text: str, max_words: int = 5) -> List[str]:
    """Extract meaningful keywords from text (skip stopwords) - Batch 2A"""
    if not text:
        return []
    words = re.findall(r"[a-zA-Z]{4,}", text.lower())
    return [w for w in words if w not in STOPWORDS][:max_words]


def _classify_hook_pattern(text: str) -> str:
    raw = _clean_text(text).lower()
    if not raw:
        return "generic"

    if re.search(r"\b(stop|don't|dont|avoid|never|before you)\b", raw):
        return "warning"
    if re.search(r"\b(mistake|mistakes|wasting|waste|killing|ruining|fail|fails)\b", raw):
        return "mistake"
    if re.search(r"\b(\d+|method|methods|ways|tips|steps)\b", raw):
        return "list"
    if re.search(r"\b(most people|everyone thinks|you think|wrong)\b", raw):
        return "myth"
    if re.search(r"\b(instead|vs|versus|rather than|actually|not this)\b", raw):
        return "contrast"
    return "generic"


def _hook_tokens_upper(text: str) -> List[str]:
    return re.findall(r"[A-Z0-9']+", (text or "").upper())


def _extract_hook_objects(text: str, max_words: int = 3) -> List[str]:
    tokens = _hook_tokens_upper(text)
    objects: List[str] = []
    for token in tokens:
        if token in _HOOK_FILLER_WORDS or token in _HOOK_CONTROL_WORDS:
            continue
        if token not in objects:
            objects.append(token)
        if len(objects) >= max_words:
            break
    return objects


def _stock_hook_text(hook: str, pattern: str) -> str:
    raw_tokens = _hook_tokens_upper(hook)
    content_tokens = [tok for tok in raw_tokens if tok not in _HOOK_FILLER_WORDS]
    object_tokens = [tok for tok in _extract_hook_objects(hook, max_words=3) if tok not in _HOOK_ACTION_WORDS]
    action_tokens = [tok for tok in content_tokens if tok in _HOOK_ACTION_WORDS]
    has_wrong = "WRONG" in content_tokens
    has_mistake = "MISTAKE" in content_tokens or "MISTAKES" in content_tokens

    # Filter out tutorial/long-form educational patterns
    tutorial_words = {"GUIDE", "BEGINNER", "TUTORIAL", "LEARN", "LEARNING", "MASTER", "COURSE", "STEP", "STEPS"}
    content_tokens = [tok for tok in content_tokens if tok not in tutorial_words]
    object_tokens = [tok for tok in object_tokens if tok not in tutorial_words]

    result_tokens: List[str]
    if pattern == "warning":
        # Prefer punchy warning patterns
        if object_tokens:
            result_tokens = ["STOP"] + object_tokens[:3]
        else:
            result_tokens = ["STOP", "AI", "TUTORIALS"]  # Default punchy pattern
    elif pattern == "mistake":
        core = object_tokens[:3] or content_tokens[:3]
        if core:
            result_tokens = ["YOUR"] + core + ["MISTAKE"]
        else:
            result_tokens = ["THE", "MISTAKE"]
    elif pattern == "list":
        # Prefer numbered punchy patterns
        if action_tokens and object_tokens:
            verb = action_tokens[0]
            obj = object_tokens[0]
            result_tokens = ["3", verb, obj, "THAT", "PAY"]
        elif object_tokens:
            result_tokens = ["3", "REAL"] + object_tokens[:2]
        else:
            result_tokens = ["3", "AI", "METHODS", "THAT", "PAY"]
    elif pattern == "myth":
        core = object_tokens[:3] or content_tokens[:3]
        if core:
            result_tokens = ["MOST", "PEOPLE", "DO"] + core + (["WRONG"] if has_wrong else [])
        else:
            result_tokens = ["MOST", "PEOPLE", "DO", "THIS", "WRONG"]
    elif pattern == "contrast":
        core = object_tokens[:3] or content_tokens[:3]
        if core:
            result_tokens = core + ["INSTEAD"]
        else:
            result_tokens = ["DO", "THIS", "INSTEAD"]
    else:
        core = object_tokens[:3] or content_tokens[:3]
        if any(tok in _HOOK_RESULT_WORDS for tok in content_tokens):
            result_tokens = (action_tokens[:1] or ["SHOW"]) + core[:2]
        else:
            # Default to punchy patterns
            if "AI" in content_tokens:
                result_tokens = ["REAL", "AI", "SIDE", "HUSTLES"]
            else:
                result_tokens = ["START"] + core[:2] if core else ["START", "HERE"]

    result_tokens = [tok for tok in result_tokens if tok]
    if not result_tokens:
        result_tokens = ["3", "AI", "METHODS", "THAT", "PAY"]  # Fallback to punchy pattern

    if len(result_tokens) > 6:
        result_tokens = result_tokens[:6]

    helper_words = {"DO", "THIS", "YOUR", "WHY", "START", "MOST", "PEOPLE", "YOU'RE", "DOING", "THE"}
    if len(result_tokens) <= 3 and all(tok not in helper_words for tok in result_tokens):
        if pattern == "myth" and has_wrong:
            result_tokens = ["YOU'RE", "DOING"] + result_tokens + ["WRONG"]
        elif pattern == "mistake":
            result_tokens = ["YOUR"] + result_tokens + (["MISTAKE"] if not has_mistake else [])
        elif pattern == "generic":
            result_tokens = ["START"] + result_tokens

    compact = []
    for tok in result_tokens:
        if tok not in compact:
            compact.append(tok)
    result_tokens = compact[:6]

    return " ".join(result_tokens[:6]).strip().upper()


def _stock_hook_visual_intent(pattern: str, hook: str = "") -> str:
    hook_upper = " ".join(_hook_tokens_upper(hook))
    has_explicit_results = any(word in hook_upper for word in _HOOK_RESULT_WORDS)
    if has_explicit_results and pattern not in {"warning", "mistake"}:
        return "proof"
    if pattern == "warning":
        return "interrupt"
    if pattern == "mistake":
        return "frustration"
    if pattern == "list":
        return "action"
    if pattern == "myth":
        return "contrast"
    if pattern == "contrast":
        return "contrast"
    return "action"


def _stock_hook_visual_description(intent: str, object_phrase: str = "") -> str:
    object_phrase = _clean_text(object_phrase)
    base = {
        "interrupt": "creator stopping a screen action abruptly, high-contrast opening, urgent motion",
        "frustration": "frustrated creator with laptop problem, overwhelmed work pressure, emotional opening",
        "proof": "clear results visual with dashboard or metrics, strong proof-first opening",
        "contrast": "wrong-versus-right contrast visual, clear comparison framing, attention-grabbing opening",
        "action": "creator taking fast purposeful action, energetic movement, decisive opening",
    }.get(intent, "creator taking fast purposeful action, energetic movement, decisive opening")
    if object_phrase:
        return f"{base}, focused on {object_phrase}"
    return base


def _stock_cta_display_text(cta: str) -> str:
    """
    Display-only CTA strengthening (spoken subtitle remains immutable).

    Conservative defaults:
    - Use CTA text first
    - If weak/empty, use neutral safe fallback
    - Uppercase, 2–6 words preferred, remove filler but keep readability
    """
    raw = _clean_text(cta).upper()
    if not raw or len(raw) < 3:
        return "FOLLOW FOR MORE"

    tokens = re.findall(r"[A-Z0-9']+", raw)
    if not tokens:
        return "FOLLOW FOR MORE"

    filler = {
        "PLEASE", "JUST", "NOW", "TODAY", "GUYS", "HEY", "ALRIGHT",
        "AND", "OR", "THE", "A", "AN", "TO", "FOR", "OF", "IN", "ON",
        "LIKE", "COMMENT", "SUBSCRIBE", "SHARE",
    }
    keep = [t for t in tokens if t not in filler]
    keep = keep or tokens[:]

    # Prefer short imperative patterns.
    if "FOLLOW" in keep:
        # Keep one helper word for readability if we'd get too robotic.
        base = ["FOLLOW"]
        tail = [t for t in keep if t != "FOLLOW"]
        if not tail:
            return "FOLLOW FOR MORE"
        out = (base + (["FOR"] if len(tail) == 1 else []) + tail)[:6]
    else:
        out = keep[:6]

    helper_words = {"FOR", "MORE", "REAL", "AI", "IDEAS", "NOW"}
    if len(out) <= 2 and not any(t in helper_words for t in out):
        out = ["FOLLOW", "FOR"] + out

    out = out[:6]
    if len(out) < 2:
        return "FOLLOW FOR MORE"
    return " ".join(out).strip().upper()


def _stock_hook_object_phrase(scene: "ScenePlan", matched_families: Optional[List[dict]] = None) -> str:
    for family in matched_families or []:
        phrase = _HOOK_OBJECT_FALLBACKS.get(family.get("label"))
        if phrase:
            return phrase
    objects = _extract_hook_objects(" ".join([scene.source_text or "", scene.subtitle or ""]), max_words=3)
    if objects:
        phrase = " ".join(tok.lower() for tok in objects[:3]).strip()
        # Avoid overly-generic/non-visual hook objects ("ai") that lead to dead stock searches.
        if "ai" in phrase.split() and not any(w in phrase for w in ["laptop", "phone", "screen", "dashboard", "email"]):
            return "laptop screen"
        if phrase in {"tutorial", "tutorials"}:
            return "laptop screen"
        return phrase
    return "creator workflow"


def _hook_query_templates(intent: str, object_phrase: str) -> List[str]:
    obj = _clean_text(object_phrase) or "creator workflow"
    templates = {
        "interrupt": [
            f"creator stopping {obj} abruptly",
            f"creator rejecting {obj} screen",
            f"shocked creator closing {obj}",
            # Generic scroll-stoppers (kept deterministic) in case the object phrase is too niche.
            "shocked surprised person reaction close up",
            "frustrated person laptop stressed work",
        ],
        "frustration": [
            f"creator frustrated with {obj}",
            f"overwhelmed creator using {obj}",
            f"stressed creator facing {obj}",
        ],
        "proof": [
            f"{obj} showing strong growth",
            f"creator checking {obj} metrics",
            f"{obj} results dashboard rising",
        ],
        "contrast": [
            f"creator comparing wrong right {obj}",
            f"confused creator choosing {obj}",
            f"{obj} wrong way versus right way",
        ],
        "action": [
            f"creator building {obj} fast",
            f"creator editing {obj} quickly",
            f"creator launching {obj} action",
        ],
    }
    return templates.get(intent, templates["action"])


def _hook_fallback_queries() -> list[str]:
    """Deterministic strong hook-only queries (reaction/stop/surprise/face)."""
    return [
        "person surprised reaction close up",
        "shocked surprised person reaction close up",
        "frustrated person laptop stressed work",
        "person shocked looking at phone close up",
        "person stopping scrolling phone reaction",
    ]


def apply_stock_hook_framework_to_scene_rows(rows: List[Dict], hook_text: str) -> List[Dict]:
    if not isinstance(rows, list) or not rows or not hook_text:
        return rows
    first = rows[0]
    if not isinstance(first, dict):
        return rows

    pattern = _classify_hook_pattern(hook_text)
    display_text = _stock_hook_text(hook_text, pattern)
    intent = _stock_hook_visual_intent(pattern, hook_text)
    object_tokens = _extract_hook_objects(hook_text, max_words=3)
    object_phrase = " ".join(tok.lower() for tok in object_tokens[:3]) if object_tokens else "creator workflow"
    visual_description = _stock_hook_visual_description(intent, object_phrase)

    updated = dict(first)
    updated["part"] = updated.get("part") or "hook"
    updated["on_screen_text"] = display_text or updated.get("on_screen_text") or updated.get("subtitle")
    updated["visual_description"] = visual_description
    updated["hook_pattern"] = pattern
    updated["hook_intent"] = intent
    rows = list(rows)
    rows[0] = updated
    return rows


def _classify_scene_intent(scene: "ScenePlan") -> str:
    if not scene:
        return "info_emphasis"
    part = (scene.part or "").lower().strip()
    if part == "hook":
        return "hook_emotion"
    if part == "cta":
        return "cta"

    blob = " ".join(
        [
            scene.source_text or "",
            scene.subtitle or "",
            scene.visual_description or "",
            " ".join(scene.keywords or []),
        ]
    ).lower()

    method_markers = {"method", "methods", "step", "steps", "ways", "tips", "tip", "how to"}
    action_markers = {
        "do", "start", "build", "create", "sell", "launch", "post", "write", "send", "edit", "ship",
        "publish", "upload", "design",
    }
    # Strict business/dashboard tokens only (avoid generic triggers like growth/revenue).
    business_visual_markers = {
        "dashboard", "analytics", "metrics", "graph", "chart", "ctr", "open rate", "kpi",
    }
    # Strong info phrases only (info_card is rare and must be justified).
    info_markers = {"why", "because", "rule"}

    if any(marker in blob for marker in method_markers) or re.search(r"\b\d+\b", blob):
        return "method_action"
    if any(marker in blob for marker in business_visual_markers):
        return "business_visual"
    if any(marker in blob for marker in info_markers):
        return "info_emphasis"
    if any(re.search(rf"\b{re.escape(token)}\b", blob) for token in action_markers):
        return "method_action"
    return "info_emphasis"


def _choose_scene_asset_type(scene: "ScenePlan", intent: str) -> str:
    intent = (intent or "").strip()
    # Controlled rollback default: stock_video unless explicitly allowed by strategy gating.
    if intent in {"hook_emotion", "method_action", "business_visual", "info_emphasis", "cta"}:
        return "stock_video"
    return "stock_video"


#: Phase 3, Gate 5 — asset sources that are real generated visuals,
#: not filler plates. Scenes with these sources never count against
#: the ``max_non_stock_scenes`` cap (the cap exists because plates
#: are filler; a generated image is a real visual).
GENERATED_VISUAL_ASSET_SOURCES = ("local-image", "local-video")
#: The plate asset types the cap counts. Nothing else increments
#: ``non_stock_used`` in ``_apply_scene_asset_strategy``.
PLATE_ASSET_TYPES = {"cta_card", "dashboard_mockup", "info_card"}


def counts_against_non_stock_cap(asset_type: str) -> bool:
    """Whether an asset type counts against the 2-scene non-stock
    cap: plates only. A generated visual (``local-image`` /
    ``local-video`` scene, or a ``generated_visual`` strategy entry)
    never counts."""
    return str(asset_type or "") in PLATE_ASSET_TYPES


def _apply_scene_asset_strategy(scenes: List["ScenePlan"]) -> dict[int, dict]:
    """
    Controlled rollback strategy (stock mode):
    - stock_video is the default
    - strict, capped non-stock usage for clarity only

    Gate 5 (Phase 3) cap-rule change, recorded: the
    ``max_non_stock_scenes = 2`` cap counts motion-plate scenes
    (plates: ``cta_card`` / ``dashboard_mockup`` / ``info_card``)
    ONLY. A generated visual — a scene whose ``asset_source`` is
    ``local-image`` or ``local-video`` — is a real visual, not
    filler, so it is never re-typed as a plate and never increments
    ``non_stock_used`` (``GENERATED_VISUAL_EXEMPT``). The same
    rule is surfaced in the Asset Router (``plan_routing_warnings``
    counts motion-plate fallbacks only).
    """
    scenes = list(scenes or [])
    strategy: dict[int, dict] = {}

    max_non_stock_scenes = 2
    max_info_cards = 1
    non_stock_used = 0
    info_used = 0

    strict_dashboard_tokens = {
        "dashboard", "analytics", "metrics", "graph", "chart", "ctr", "open rate", "kpi",
    }
    loose_dashboard_tokens = {
        "growth", "revenue", "sales", "reach", "subscribers", "subscriber", "newsletter", "email",
    }
    strong_info_phrases = {"why", "because", "rule"}

    def _scene_blob(s: "ScenePlan") -> str:
        return " ".join(
            [
                s.source_text or "",
                s.subtitle or "",
                str(getattr(s, "on_screen_text", "") or ""),
                s.visual_description or "",
                " ".join(s.keywords or []),
            ]
        ).lower()

    last_scene_idx = max((int(s.idx) for s in scenes), default=0)

    for scene in scenes:
        idx = int(scene.idx)
        part = (scene.part or "").lower().strip()
        intent = _classify_scene_intent(scene)
        blob = _scene_blob(scene)

        # Gate 5: a generated visual is exempt from the cap — it
        # keeps its own clip and never counts as a plate.
        if (getattr(scene, "asset_source", "") or "") in (
            GENERATED_VISUAL_ASSET_SOURCES
        ):
            strategy[idx] = {
                "intent": intent,
                "asset_type": "generated_visual",
                "reason": "GENERATED_VISUAL_EXEMPT",
            }
            print(
                "[ASSET_STRATEGY] "
                f"scene={idx} part={part} intent={intent} asset_type=generated_visual reason=GENERATED_VISUAL_EXEMPT"
            )
            continue

        # Coherence override: narration/action scenes should stay stock_video.
        if part == "hook":
            asset_type = "stock_video"
            reason = "FORCED_STOCK_HOOK"
        elif intent == "method_action":
            asset_type = "stock_video"
            reason = "FORCED_STOCK_METHOD_ACTION"
        else:
            # Priority selection with caps.
            if part == "cta" and idx == last_scene_idx:
                if non_stock_used >= max_non_stock_scenes:
                    asset_type = "stock_video"
                    reason = "NON_STOCK_CAP_REACHED"
                else:
                    asset_type = "cta_card"
                    reason = "CTA_LAST_SCENE"
                    non_stock_used += 1
            elif any(tok in blob for tok in strict_dashboard_tokens):
                if non_stock_used >= max_non_stock_scenes:
                    asset_type = "stock_video"
                    reason = "NON_STOCK_CAP_REACHED"
                else:
                    asset_type = "dashboard_mockup"
                    reason = "DASHBOARD_STRICT_TOKEN_MATCH"
                    non_stock_used += 1
            elif any(tok in blob for tok in loose_dashboard_tokens) and not any(tok in blob for tok in strict_dashboard_tokens):
                asset_type = "stock_video"
                reason = "DASHBOARD_TOKEN_NOT_STRICT_ENOUGH"
            elif any(tok in blob for tok in strong_info_phrases):
                if info_used >= max_info_cards:
                    asset_type = "stock_video"
                    reason = "INFO_CARD_CAP_REACHED"
                elif non_stock_used >= max_non_stock_scenes:
                    asset_type = "stock_video"
                    reason = "NON_STOCK_CAP_REACHED"
                else:
                    asset_type = "info_card"
                    reason = "INFO_CARD_STRONG_PHRASE"
                    info_used += 1
                    non_stock_used += 1
            else:
                asset_type = "stock_video"
                reason = "DEFAULT_STOCK"

        strategy[idx] = {"intent": intent, "asset_type": asset_type, "reason": reason}
        print(
            "[ASSET_STRATEGY] "
            f"scene={idx} part={part} intent={intent} asset_type={asset_type} reason={reason}"
        )

    return strategy


def _apply_stock_scene_pacing_clamps(scenes: List["ScenePlan"]) -> List["ScenePlan"]:
    """
    Tight pacing for stock-mode retention.
    Reflows start/end sequentially so captions, renders, and assembly stay consistent.
    """
    cursor = 0.0
    for scene in scenes or []:
        part = (scene.part or "").lower().strip()
        raw_d = float(max(0.0, (scene.end - scene.start)))
        if part in {"hook", "cta"}:
            dur = min(2.5, max(1.6, raw_d))
        else:
            dur = max(2.0, min(3.5, max(1.6, raw_d)))
        scene.start = round(cursor, 2)
        cursor += dur
        scene.end = round(cursor, 2)
    return scenes


_CARD_W = 1080
_CARD_H = 1920

# A fallback motion-plate must never ship darker than a stock clip the
# fetcher would reject (stock luma floor is 26; L2's plates measured
# 16.5 / 23.2 and read as a black void on screen).
PLATE_MIN_MEAN_LUMA = 26.0


def _plate_title(text: str) -> str:
    """Uppercase headline for a motion-plate card.

    Spaces are KEPT so the title wraps into readable lines. The old
    pattern used ``\\\\s`` inside a raw string, which matches a literal
    backslash + ``s`` — spaces were stripped, the headline glued into
    one unbreakable token (``DOESTHETALKING``), and the single token
    ran to the frame edge (L2).
    """
    title = _clean_text(text or "").strip().upper()
    title = re.sub(r"[^A-Z0-9\s'’\-]", "", title)
    return title or "KEY IDEA"


def _ensure_plate_luma(img, floor: float = PLATE_MIN_MEAN_LUMA):
    """Brighten a plate image until its mean luma clears ``floor``.

    The designed palette should already clear it; this is the guard
    that makes "never black" a property of the builder rather than of
    one palette choice. At most two brightness passes, then returns
    the image as-is (never raises, never loops forever).
    """
    from PIL import ImageEnhance, ImageStat

    for _ in range(2):
        try:
            luma = float(ImageStat.Stat(img.convert("L")).mean[0])
        except Exception:
            return img
        if luma >= floor:
            return img
        img = ImageEnhance.Brightness(img).enhance(1.6)
        img = ImageEnhance.Contrast(img).enhance(1.1)
    return img



def _stable_seed(*parts: str) -> int:
    blob = "|".join([str(p or "") for p in parts]).encode("utf-8")
    return int(hashlib.md5(blob).hexdigest()[:8], 16)


def _try_load_font(size: int, bold: bool = False):
    from PIL import ImageFont
    candidates = []
    if os.name == "nt":
        base = Path(os.environ.get("WINDIR", "C:\\Windows")) / "Fonts"
        candidates.extend(
            [
                base / ("arialbd.ttf" if bold else "arial.ttf"),
                base / ("calibrib.ttf" if bold else "calibri.ttf"),
                base / ("segoeuib.ttf" if bold else "segoeui.ttf"),
            ]
        )
    candidates.extend(
        [
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        ]
    )
    for path in candidates:
        try:
            if path.exists():
                return ImageFont.truetype(str(path), size=size)
        except Exception:
            continue
    try:
        return ImageFont.truetype("DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf", size=size)
    except Exception:
        return ImageFont.load_default()


def _wrap_text(draw, text: str, font, max_width: int, max_lines: int) -> list[str]:
    words = [w for w in re.split(r"\s+", _clean_text(text)) if w]
    if not words:
        return [""]
    lines: list[str] = []
    current: list[str] = []

    def _fits(candidate: str) -> bool:
        try:
            bbox = draw.textbbox((0, 0), candidate, font=font)
            width = bbox[2] - bbox[0]
            return width <= max_width
        except Exception:
            return len(candidate) <= max(10, int(max_width / 20))

    for word in words:
        cand = " ".join(current + [word])
        if not current:
            # If a single token is too long (no spaces), hard-truncate so we never overflow.
            if not _fits(word):
                trimmed = word
                while trimmed and not _fits(trimmed + "…"):
                    trimmed = trimmed[:-1]
                current.append((trimmed + "…") if trimmed else "…")
            else:
                current.append(word)
            continue
        if _fits(cand):
            current.append(word)
            continue
        lines.append(" ".join(current))
        current = [word]
        if len(lines) >= max_lines:
            break

    if len(lines) < max_lines and current:
        lines.append(" ".join(current))

    if len(lines) > max_lines:
        lines = lines[:max_lines]

    if len(lines) == max_lines and len(words) > sum(len(l.split()) for l in lines):
        lines[-1] = lines[-1].rstrip(" .") + "…"
    return lines


def _wrap_text_with_shrink(draw, text: str, sizes, max_width: int, max_lines: int):
    """Wrap a headline, shrinking the font until every word fits.

    L2 fix (Dec 5): wrapping alone truncates a long headline after
    ``max_lines`` ("YOUR LEGS PREDICT HOW…") — the words are lost even
    though nothing overflows. Try each size in ``sizes`` (largest
    first) and return the first ``(font, lines)`` whose lines carry
    every word with no truncation marker. Falls back to the smallest
    size with truncation, so the headline still never runs off the
    card edge.
    """
    words = [w for w in re.split(r"\s+", _clean_text(text)) if w]
    for size in sizes:
        font = _try_load_font(size, bold=True)
        lines = _wrap_text(draw, text, font, max_width=max_width, max_lines=max_lines)
        complete = sum(len(line.split()) for line in lines) >= len(words)
        truncated = any(line.endswith("…") for line in lines)
        if complete and not truncated:
            return font, lines
    font = _try_load_font(sizes[-1], bold=True)
    return font, _wrap_text(
        draw, text, font, max_width=max_width, max_lines=max_lines
    )


def _ffmpeg_image_to_mp4(
    image_path: Path,
    out_path: Path,
    duration: float,
    fps: int = 30,
    *,
    zoom_start: float = 1.0,
    zoom_end: float = 1.03,
    pan_px: int = 0,
) -> bool:
    import subprocess

    duration = float(max(1.2, duration))
    out_path.parent.mkdir(parents=True, exist_ok=True)

    render_fps = int(max(24, min(60, fps)))
    frames = max(2, int(round(duration * render_fps)))
    frames_minus_1 = max(1, frames - 1)
    z0 = float(max(1.0, zoom_start))
    z1 = float(max(z0, zoom_end))
    pan = int(max(-60, min(60, int(pan_px or 0))))

    # Deterministic, lightweight micro-motion:
    # - scale+crop to fill vertical frame
    # - zoompan from z0->z1 across frames
    # - optional tiny vertical drift in pixels (pan)
    pan_expr = f"+({pan})*((on/{frames_minus_1})-0.5)" if pan else ""
    vf = (
        f"scale={FAST_TARGET_W}:{FAST_TARGET_H}:force_original_aspect_ratio=increase,"
        f"crop={FAST_TARGET_W}:{FAST_TARGET_H},"
        "zoompan="
        f"z='{z0:.4f}+({(z1 - z0):.4f})*(on/{frames_minus_1})'"
        ":x='iw/2-(iw/zoom/2)'"
        f":y='ih/2-(ih/zoom/2){pan_expr}'"
        f":d=1:s={FAST_TARGET_W}x{FAST_TARGET_H}:fps={render_fps},"
        "format=yuv420p"
    )
    # Phase 3, Gate 4: encoder via get_encoder() (NVENC where usable,
    # libx264 otherwise). Quality stays 20 — this gate changes the
    # codec selection, not the plate quality.
    codec, encoder_args = get_encoder(quality="20")
    cmd = [
        "ffmpeg",
        "-y",
        "-loop",
        "1",
        "-i",
        str(image_path),
        "-t",
        f"{duration:.2f}",
        "-r",
        str(render_fps),
        "-vf",
        vf,
        "-c:v",
        codec,
        *encoder_args,
        "-movflags",
        "+faststart",
        str(out_path),
    ]
    try:
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except Exception:
        return False


def _image_to_mp4(
    image_path: Path,
    out_path: Path,
    duration: float,
    fps: int = 30,
    *,
    zoom_start: float = 1.0,
    zoom_end: float = 1.03,
    pan_px: int = 0,
) -> dict:
    ffmpeg_success = _ffmpeg_image_to_mp4(
        image_path=image_path,
        out_path=out_path,
        duration=duration,
        fps=fps,
        zoom_start=zoom_start,
        zoom_end=zoom_end,
        pan_px=pan_px,
    )
    if ffmpeg_success:
        return {"ffmpeg_success": True, "fallback_used": False}

    # Fallback to MoviePy if ffmpeg invocation fails (MoviePy is already a stable dependency here).
    from moviepy.editor import ImageClip

    duration = float(max(1.2, duration))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    render_fps = int(max(24, min(60, fps)))
    clip = ImageClip(str(image_path)).set_duration(duration).set_fps(render_fps)
    clip.write_videofile(
        str(out_path),
        codec="libx264",
        audio=False,
        fps=render_fps,
        ffmpeg_params=["-pix_fmt", "yuv420p", "-movflags", "+faststart"],
        logger=None,
    )
    clip.close()
    return {"ffmpeg_success": False, "fallback_used": True}


def _render_info_card(scene: "ScenePlan", run_id: str) -> tuple[str, dict]:
    from PIL import Image, ImageDraw

    duration = float(max(1.6, (scene.end - scene.start)))
    png_path = TEMP_DIR / f"{run_id}_scene_{scene.idx}_info.png"
    out_path = RAW_DIR / f"{run_id}_scene_{scene.idx}_info.mp4"

    # Designed plate, never a black void (L2 fix): the old near-black
    # gradient (top (18,20,32) -> bottom (6,8,14), mean luma 16.5) read
    # as empty black on screen. This palette is visibly lit — mean
    # luma clears the stock floor (26) — and _ensure_plate_luma below
    # enforces that floor on the finished image.
    img = Image.new("RGB", (_CARD_W, _CARD_H), (38, 48, 78))
    draw = ImageDraw.Draw(img)
    # Lit gradient background.
    top = (66, 82, 128)
    bottom = (26, 32, 60)
    for yy in range(_CARD_H):
        t = yy / float(max(1, _CARD_H - 1))
        col = (
            int(top[0] * (1 - t) + bottom[0] * t),
            int(top[1] * (1 - t) + bottom[1] * t),
            int(top[2] * (1 - t) + bottom[2] * t),
        )
        draw.line([(0, yy), (_CARD_W, yy)], fill=col)

    # Light overlays to enforce hierarchy (headline band + footer band).
    try:
        from PIL import Image as _PILImage

        overlay = _PILImage.new("RGBA", (_CARD_W, _CARD_H), (0, 0, 0, 0))
        od = ImageDraw.Draw(overlay)
        od.rectangle([0, 0, _CARD_W, int(_CARD_H * 0.44)], fill=(0, 0, 0, 34))
        od.rectangle([0, int(_CARD_H * 0.70), _CARD_W, _CARD_H], fill=(0, 0, 0, 26))
        img = _PILImage.alpha_composite(img.convert("RGBA"), overlay).convert("RGB")
        draw = ImageDraw.Draw(img)
    except Exception:
        pass
    draw.rectangle([0, 0, _CARD_W, 170], fill=(40, 52, 88))
    draw.rectangle([0, 168, _CARD_W, 178], fill=(255, 210, 64))

    display = _clean_text(getattr(scene, "on_screen_text", "") or scene.subtitle or scene.source_text or "")
    title = _plate_title(display)

    # Shrink the font before truncating: a long headline keeps all its
    # words at a smaller size instead of losing them to "…" (L2 fix).
    title_font, title_lines = _wrap_text_with_shrink(
        draw, title, [104, 88, 72, 60, 48], max_width=980, max_lines=2
    )
    y = 250
    for line in title_lines:
        draw.text((60, y), line, font=title_font, fill=(255, 255, 255))
        y += 118

    # No body text on the plate (L2 fix): the body was the narration /
    # subtitle — the same words the ASS karaoke layer speaks at the same
    # time. The plate carries the headline only; the karaoke is the
    # single spoken-word layer.
    img = _ensure_plate_luma(img)
    img.save(png_path, "PNG")
    zoom_start = 1.0
    zoom_end = 1.04  # allowed slightly stronger for info scenes
    pan_px = 0
    meta = _image_to_mp4(
        image_path=png_path,
        out_path=out_path,
        duration=duration,
        fps=30,
        zoom_start=zoom_start,
        zoom_end=zoom_end,
        pan_px=pan_px,
    )
    return str(out_path), {
        "duration": duration,
        "zoom_start": zoom_start,
        "zoom_end": zoom_end,
        "pan_px": pan_px,
        **meta,
    }


def _dashboard_labels_for_scene(scene: "ScenePlan", matched_families: Optional[List[dict]] = None) -> list[str]:
    labels: list[str] = []
    families = [f.get("label") for f in (matched_families or []) if isinstance(f, dict)]
    blob = " ".join([scene.source_text or "", scene.subtitle or "", " ".join(scene.keywords or [])]).lower()

    if "email_list" in families or any(tok in blob for tok in ["email", "newsletter", "subscriber", "subscribers", "open rate"]):
        labels = ["SUBSCRIBERS", "OPEN RATE", "SPONSORS"]
    elif any(f in families for f in ["digital_products", "prompt_products"]) or any(tok in blob for tok in ["template", "templates", "download", "downloads", "listing", "listings"]):
        labels = ["SALES", "DOWNLOADS", "LISTINGS"]
    elif "growth_analytics" in families or any(tok in blob for tok in ["analytics", "dashboard", "growth", "ctr", "reach", "views"]):
        labels = ["CTR", "REACH", "GROWTH"]
    elif "sponsors" in families or "sponsor" in blob:
        labels = ["SPONSORS", "DEALS", "CPM"]
    else:
        labels = ["CTR", "REACH", "GROWTH"]

    return labels[:3]


def _dashboard_values_for_labels(labels: list[str], seed: int) -> list[str]:
    import random

    rng = random.Random(seed)
    values: list[str] = []
    for label in labels:
        key = (label or "").upper().strip()
        if key in {"SUBSCRIBERS", "REACH"}:
            base = rng.randint(8_000, 180_000)
            values.append(f"{base/1000:.1f}K")
        elif key in {"SALES", "DOWNLOADS", "LISTINGS", "DEALS", "SPONSORS"}:
            base = rng.randint(18, 420)
            values.append(str(base))
        elif key in {"OPEN RATE", "CTR"}:
            pct = rng.uniform(1.8, 58.0)
            values.append(f"{pct:.1f}%")
        elif key == "GROWTH":
            pct = rng.uniform(6.0, 120.0)
            values.append(f"+{pct:.0f}%")
        elif key == "CPM":
            dollars = rng.uniform(6.0, 48.0)
            values.append(f"${dollars:.0f}")
        else:
            values.append(str(rng.randint(10, 99)))
    return values


def _render_dashboard_mockup(scene: "ScenePlan", run_id: str) -> tuple[str, dict]:
    from PIL import Image, ImageDraw

    duration = float(max(1.6, (scene.end - scene.start)))
    png_path = TEMP_DIR / f"{run_id}_scene_{scene.idx}_dash.png"
    out_path = RAW_DIR / f"{run_id}_scene_{scene.idx}_dash.mp4"

    matched_families = _match_concept_families(scene)
    labels = _dashboard_labels_for_scene(scene, matched_families=matched_families)
    values = _dashboard_values_for_labels(labels, seed=_stable_seed(run_id, str(scene.idx), "dash"))

    img = Image.new("RGB", (_CARD_W, _CARD_H), (12, 14, 20))
    draw = ImageDraw.Draw(img)

    draw.rounded_rectangle([50, 180, _CARD_W - 50, _CARD_H - 180], radius=32, fill=(22, 28, 42))
    draw.rounded_rectangle([70, 210, _CARD_W - 70, 320], radius=24, fill=(18, 24, 38))
    head_font = _try_load_font(54, bold=True)
    draw.text((95, 240), "DASHBOARD", font=head_font, fill=(245, 245, 245))

    tile_font = _try_load_font(40, bold=True)
    value_font = _try_load_font(62, bold=True)

    tile_w = int((_CARD_W - 140 - 40) / 2)
    x0 = 90
    y0 = 380
    gap = 40

    tiles = [
        (x0, y0, x0 + tile_w, y0 + 280),
        (x0 + tile_w + gap, y0, x0 + 2 * tile_w + gap, y0 + 280),
        (x0, y0 + 320, x0 + tile_w, y0 + 600),
    ]
    for idx, rect in enumerate(tiles[:3]):
        draw.rounded_rectangle(rect, radius=28, fill=(16, 20, 32))
        label = labels[idx] if idx < len(labels) else "METRIC"
        value = values[idx] if idx < len(values) else "0"
        draw.text((rect[0] + 28, rect[1] + 26), label, font=tile_font, fill=(210, 220, 240))
        draw.text((rect[0] + 28, rect[1] + 110), value, font=value_font, fill=(255, 210, 64))

    chart_left = 90
    chart_top = y0 + 980
    chart_right = _CARD_W - 90
    chart_bottom = _CARD_H - 260
    draw.rounded_rectangle([chart_left, chart_top, chart_right, chart_bottom], radius=28, fill=(16, 20, 32))

    points = []
    import random
    rng = random.Random(_stable_seed(run_id, str(scene.idx), "spark"))
    n = 10

    # Gridlines for realism.
    grid_col = (38, 46, 64)
    for i in range(1, 5):
        yy = chart_top + int((chart_bottom - chart_top) * (i / 5.0))
        draw.line([(chart_left + 24, yy), (chart_right - 24, yy)], fill=grid_col, width=3)

    # Bar shapes behind the line for a "dashboard" feel.
    bar_w = int((chart_right - chart_left - 120) / n)
    bar_base = chart_bottom - 46
    for i in range(n):
        xx = chart_left + 60 + i * bar_w
        h = rng.randint(40, int((chart_bottom - chart_top) * 0.45))
        draw.rounded_rectangle([xx, bar_base - h, xx + int(bar_w * 0.7), bar_base], radius=10, fill=(26, 32, 50))

    for i in range(n):
        x = chart_left + 40 + int((chart_right - chart_left - 80) * (i / (n - 1)))
        y = chart_bottom - 56 - rng.randint(20, int((chart_bottom - chart_top) * 0.65))
        points.append((x, y))
    for i in range(len(points) - 1):
        draw.line([points[i], points[i + 1]], fill=(255, 210, 64), width=8)

    img.save(png_path, "PNG")
    zoom_start = 1.0
    zoom_end = 1.03
    pan_px = 10
    meta = _image_to_mp4(
        image_path=png_path,
        out_path=out_path,
        duration=duration,
        fps=30,
        zoom_start=zoom_start,
        zoom_end=zoom_end,
        pan_px=pan_px,
    )
    return str(out_path), {
        "duration": duration,
        "zoom_start": zoom_start,
        "zoom_end": zoom_end,
        "pan_px": pan_px,
        **meta,
    }


def _render_cta_card(scene: "ScenePlan", run_id: str) -> tuple[str, dict]:
    from PIL import Image, ImageDraw

    duration = float(max(1.6, (scene.end - scene.start)))
    png_path = TEMP_DIR / f"{run_id}_scene_{scene.idx}_cta.png"
    out_path = RAW_DIR / f"{run_id}_scene_{scene.idx}_cta.mp4"

    # CTA must be conservative and script-aligned: prefer spoken subtitle/source_text.
    raw = _clean_text(scene.subtitle or scene.source_text or "")
    words = re.findall(r"[A-Za-z0-9']+", raw)
    if len(words) < 2:
        blob = " ".join([scene.source_text or "", scene.subtitle or "", " ".join(scene.keywords or [])]).lower()
        if any(tok in blob for tok in ["ai", "prompt", "chatgpt"]):
            raw = "FOLLOW FOR REAL AI IDEAS"
        else:
            raw = "FOLLOW FOR MORE"

    title = _plate_title(raw)

    # Lit color scheme (L2 fix): the old near-black background (8,8,12,
    # mean luma 23.2) read as a black void. Same layout, visibly lit —
    # _ensure_plate_luma below enforces the stock luma floor (26).
    bg_color = (24, 30, 52)
    card_bg = (48, 58, 92)  # Lighter card background
    accent_color = (255, 193, 7)  # More vibrant gold accent
    text_color = (255, 255, 255)  # Pure white for maximum contrast

    img = Image.new("RGB", (_CARD_W, _CARD_H), bg_color)
    draw = ImageDraw.Draw(img)

    # Main card with enhanced styling
    card_x1, card_y1 = 60, 480
    card_x2, card_y2 = _CARD_W - 60, 1450
    draw.rounded_rectangle([card_x1, card_y1, card_x2, card_y2], radius=52, fill=card_bg)

    # Enhanced accent bar with gradient effect
    accent_height = 80
    draw.rounded_rectangle([card_x1, card_y1, card_x2, card_y1 + accent_height], radius=0, fill=accent_color)

    # Add subtle inner shadow/highlight for depth
    highlight_color = (66, 74, 104)
    draw.rounded_rectangle([card_x1 + 8, card_y1 + 8, card_x2 - 8, card_y1 + accent_height - 8], radius=44, fill=highlight_color)

    # Improved typography with better spacing and hierarchy
    # Shrink before truncating (L2 fix): same helper as the info card.
    title_font, lines = _wrap_text_with_shrink(
        draw, title, [96, 80, 64, 48], max_width=880, max_lines=3
    )

    # Better vertical spacing and positioning
    line_height = 124  # Increased spacing
    total_text_height = len(lines) * line_height
    start_y = card_y1 + accent_height + 80  # More space from accent bar

    for i, line in enumerate(lines):
        y = start_y + i * line_height
        # Add subtle text shadow for depth
        draw.text((card_x1 + 52, y + 2), line, font=title_font, fill=(0, 0, 0))
        draw.text((card_x1 + 50, y), line, font=title_font, fill=text_color)

    img = _ensure_plate_luma(img)
    img.save(png_path, "PNG")
    zoom_start = 1.0
    zoom_end = 1.04  # allowed slightly stronger for CTA, keep readable
    pan_px = 0
    meta = _image_to_mp4(
        image_path=png_path,
        out_path=out_path,
        duration=duration,
        fps=30,
        zoom_start=zoom_start,
        zoom_end=zoom_end,
        pan_px=pan_px,
    )
    return str(out_path), {
        "duration": duration,
        "zoom_start": zoom_start,
        "zoom_end": zoom_end,
        "pan_px": pan_px,
        **meta,
    }


def _visual_description_tokens(visual_desc: str) -> str:
    """Extract meaningful tokens from visual description - Batch 2A"""
    if not visual_desc:
        return ""
    _TEMPLATE_NOISE = {
        "high", "contrast", "opening", "motion", "symbolic", "matching",
        "concept", "relevant", "explanatory", "metaphor", "tied",
        "result", "oriented", "clean", "style", "ending", "action",
        "broll", "b-roll", "vertical", "cinematic",
    }
    _LOW_SIGNAL = {
        "dark", "black", "night", "shadow", "silhouette", "background", "gradient",
        "animation", "graphics", "symbol", "symbols", "neon", "overlay", "text",
    }
    vd_tokens = [
        w for w in re.findall(r"[a-zA-Z]{4,}", visual_desc.lower())
        if w not in STOPWORDS and w not in _TEMPLATE_NOISE and w not in _LOW_SIGNAL
    ]
    return " ".join(vd_tokens[:4]) if vd_tokens else ""


_CONCEPT_FAMILY_MAP: List[dict] = [
    {
        "label": "digital_products",
        "phrases": ["digital product", "digital products", "digital downloads", "template marketplace"],
        "queries": [
            "digital product mockup online store",
            "selling digital downloads ecommerce",
            "tablet product listing creator business",
            "template marketplace digital files",
        ],
    },
    {
        "label": "prompt_products",
        "phrases": ["ai prompts", "sell prompts", "digital prompts", "prompt product"],
        "queries": [
            "chatgpt prompt writing laptop",
            "digital prompt product storefront",
            "creator selling digital prompts",
        ],
    },
    {
        "label": "explainer_videos",
        "phrases": ["explainer video", "explainer videos", "video editing", "editing timeline"],
        "queries": [
            "video editing timeline laptop",
            "editor creating marketing video",
            "small business promo video editing",
            "camera production editing workspace",
        ],
    },
    {
        "label": "small_business",
        "phrases": ["small business", "small businesses", "business owner", "local business"],
        "queries": [
            "small business owner shop laptop",
            "local business marketing workspace",
            "entrepreneur packaging orders storefront",
        ],
    },
    {
        "label": "email_list",
        "phrases": ["email list", "newsletter", "subscriber", "subscribers", "email campaign"],
        "queries": [
            "email marketing dashboard analytics",
            "newsletter subscriber growth screen",
            "email campaign metrics laptop",
        ],
    },
    {
        "label": "sponsors",
        "phrases": ["sponsor", "sponsors", "sponsorship", "brand deal", "brand partnership"],
        "queries": [
            "brand partnership marketing meeting",
            "creator sponsorship deal laptop",
            "advertising partnership analytics",
        ],
    },
    {
        "label": "growth_analytics",
        "phrases": ["growth", "analytics", "dashboard", "subscriber growth", "audience growth"],
        "queries": [
            "growth chart analytics dashboard",
            "subscriber count social analytics",
            "business metrics upward graph",
        ],
    },
]


def _match_concept_families(scene: ScenePlan) -> List[dict]:
    haystack = " ".join(
        [
            scene.source_text or "",
            scene.subtitle or "",
            scene.visual_description or "",
            " ".join(scene.keywords or []),
        ]
    ).lower()
    return [family for family in _CONCEPT_FAMILY_MAP if any(phrase in haystack for phrase in family["phrases"])]


def _infer_stock_archetype(query: str, clip_title: str, scene_part: str) -> str:
    tokens = set(re.findall(r"[a-z0-9']+", f"{query} {clip_title}".lower()))
    if {"desk", "typing"}.issubset(tokens) or (
        ("laptop" in tokens or "computer" in tokens) and ("desk" in tokens or "workspace" in tokens)
    ):
        return "desk_typing"
    if "meeting" in tokens or "conference" in tokens:
        return "meeting_room"
    if "phone" in tokens or "smartphone" in tokens or "mobile" in tokens or "scroll" in tokens:
        return "phone_scroll"
    if "money" in tokens or "cash" in tokens or "wallet" in tokens or "dollar" in tokens:
        return "money_closeup"
    if "editing" in tokens or "editor" in tokens or "timeline" in tokens:
        return "editing_timeline"
    if "camera" in tokens or "production" in tokens or "filming" in tokens:
        return "camera_production"
    if "email" in tokens or "newsletter" in tokens or "subscriber" in tokens or "inbox" in tokens:
        return "email_dashboard"
    if "growth" in tokens or "chart" in tokens or "analytics" in tokens or "dashboard" in tokens or "graph" in tokens:
        return "growth_chart"
    if "creator" in tokens or "talking" in tokens or "speaking" in tokens or "reaction" in tokens:
        return "creator_talking"
    if "abstract" in tokens or "graphic" in tokens or "graphics" in tokens or "animation" in tokens:
        return "abstract_graphics"
    if "office" in tokens or "business" in tokens or "professional" in tokens or "workspace" in tokens:
        return "generic_office"
    return "other"


def _infer_environment_family(query: str, clip_title: str) -> str:
    tokens = set(re.findall(r"[a-z0-9']+", f"{query} {clip_title}".lower()))
    if any(token in tokens for token in {"reaction", "shocked", "surprised", "frustrated", "overwhelmed", "face"}):
        return "person_reaction"
    if "timeline" in tokens or "editing" in tokens or "editor" in tokens:
        return "editing_timeline"
    if any(token in tokens for token in {"dashboard", "analytics", "metrics", "graph", "chart", "subscriber", "ctr"}):
        return "dashboard_screen"
    if any(token in tokens for token in {"phone", "mobile", "smartphone", "scroll", "scrolling", "tap", "tapping"}):
        return "phone_hand"
    if any(token in tokens for token in {"monitor", "screen", "ui", "interface", "website", "inbox"}) and not any(
        token in tokens for token in {"dashboard", "analytics", "metrics", "graph", "chart"}
    ):
        return "monitor_ui"
    if ("laptop" in tokens or "computer" in tokens) and any(
        token in tokens for token in {"close", "closeup", "typing", "hands", "keyboard"}
    ):
        return "laptop_closeup"
    if any(token in tokens for token in {"desk", "workspace", "office", "keyboard", "mouse"}):
        return "desk_setup"
    return "other"


def _token_overlap_ratio(left_tokens: set[str], right_tokens: set[str]) -> float:
    if not left_tokens or not right_tokens:
        return 0.0
    overlap = len(left_tokens.intersection(right_tokens))
    return overlap / float(max(1, min(len(left_tokens), len(right_tokens))))


def _build_visual_profile(
    scene: ScenePlan,
    query: str,
    clip_title: str,
    clip_source: str,
    matched_concepts: Optional[List[dict]] = None,
) -> dict:
    tokens = {
        token
        for token in re.findall(r"[a-zA-Z0-9']+", f"{query} {clip_title}".lower())
        if token not in STOPWORDS
    }
    archetype = _infer_stock_archetype(query, clip_title, scene.part)
    if "tablet" in str(clip_title or "").lower() or "tablet" in str(query or "").lower():
        archetype = "tablet"
    environment_family = _infer_environment_family(query, clip_title)
    return {
        "scene_idx": scene.idx,
        "scene_part": scene.part,
        "query": query,
        "clip_title": clip_title,
        "clip_source": clip_source,
        "archetype": archetype,
        "environment_family": environment_family,
        "tokens": tokens,
        "matched_concepts": [family["label"] for family in (matched_concepts or [])],
    }


def _scene_query_candidates(scene: ScenePlan) -> List[str]:
    """
    Build a prioritised list (3-4 only) of stock-footage search queries for a scene.
    
    Hook scenes: use high-impact emotional templates
    Other scenes: base + contextual + fallback (3 queries max)
    
    Batch 2A: Minimal, well-logged approach.
    """
    candidates: List[str] = []
    matched_families = _match_concept_families(scene)

    if scene.part == "hook":
        hook_seed = " ".join(
            [
                scene.source_text or "",
                scene.subtitle or "",
                scene.visual_description or "",
            ]
        ).strip()
        pattern = _classify_hook_pattern(hook_seed)
        intent = _stock_hook_visual_intent(pattern, hook_seed)
        object_phrase = _stock_hook_object_phrase(scene, matched_families)

        candidates.extend(
            [
                "shocked surprised person reaction close up",
                "person stopping scrolling phone reaction",
                "person clicking laptop frustrated reaction",
                "person surprised reaction close up",
            ]
        )
        candidates.extend(_hook_query_templates(intent, object_phrase))

        for family in matched_families[:2]:
            for family_query in family["queries"][:2]:
                family_clean = _clean_text(family_query)
                if family_clean and family_clean not in candidates:
                    candidates.append(family_clean)

        context_words = _extract_meaningful_words(hook_seed, max_words=3)
        if context_words:
            context_phrase = " ".join(context_words[:3]).lower()
            context_query = f"creator using {context_phrase} fast"
            if context_query not in candidates:
                candidates.append(context_query)
        candidates = candidates[:4]
    elif scene.part == "cta":
        # CTA must be action-oriented and explicitly "follow/phone" driven.
        # Keep deterministic and avoid weak generic success/nature clips.
        base = [
            "creator posting video on phone social app",
            "person tapping follow button on phone screen",
            "creator pointing to follow button on phone",
            "hand scrolling social media feed on phone",
            "finger tapping follow on phone close up",
        ]
        # If we have meaningful CTA words, include them, but enforce phone/follow token presence.
        cta_seed = _clean_text(" ".join([scene.source_text or "", scene.subtitle or "", getattr(scene, "on_screen_text", "") or ""]))
        seed_words = _extract_meaningful_words(cta_seed, max_words=4)
        if seed_words:
            # Dedup common words to avoid "phone phone ... phone" style queries.
            dedup = []
            for w in seed_words:
                if w not in dedup:
                    dedup.append(w)
            base.insert(0, f"person tapping follow on phone {(' '.join(dedup)).lower()}")

        must_have = {"phone", "scroll", "scrolling", "tap", "tapping", "follow", "creator"}
        filtered: list[str] = []
        for q in base:
            ql = q.lower()
            if any(tok in ql for tok in must_have):
                filtered.append(q)
        candidates = filtered[:4]
    else:
        # Role-aware query scaffolds to satisfy strict progression gates and improve stock availability.
        role = str(getattr(scene, "role_label", "") or "").strip().lower()
        scene_blob = " ".join([scene.source_text or "", scene.subtitle or "", scene.visual_description or ""]).lower()
        scene_specific_prepended = False

        # Scene-specific overrides come first so tool/action beats do not collapse into repeated dashboards.
        if any(tok in scene_blob for tok in ["capcut", "editing", "edit", "timeline", "captions", "auto-captions", "video"]):
            candidates.extend(
                [
                    "video editing timeline laptop",
                    "editor working on video timeline screen",
                    "creator editing short form video on computer",
                ]
            )
            scene_specific_prepended = True
        elif any(tok in scene_blob for tok in ["canva", "thumbnail", "thumbnails", "design", "mockup", "template", "product mockup"]):
            candidates.extend(
                [
                    "designer creating thumbnail on laptop screen",
                    "graphic designer working on laptop layout",
                    "creator making product mockup on laptop",
                ]
            )
            scene_specific_prepended = True
        elif any(tok in scene_blob for tok in ["chatgpt", "perplexity", "research", "writing", "outline", "outlines"]):
            candidates.extend(
                [
                    "person typing research on laptop screen",
                    "searching information on computer screen close up",
                    "writer working on laptop document fast",
                    "online research on computer screen close up",
                ]
            )
            scene_specific_prepended = True

        # Scene-derived queries come first (issue #158): build them from the scene's own
        # text / visual description / keywords. Role templates are a last-resort fallback.
        derived: List[str] = []
        if not scene_specific_prepended:
            # Keep concept-family queries but leave space for scene-specific tokens.
            for family in matched_families[:2]:
                derived.extend(family["queries"][:1])

            # Graphic-overlay language ("stopwatch graphic overlay / split-screen") has no
            # stock equivalent, so strip it from the visual description before deriving words.
            overlay_noise = {
                "graphic", "graphics", "overlay", "overlays", "split", "screen", "splitscreen",
                "text", "animation", "animated", "title", "caption", "captions", "lower", "third",
            }
            visual_clean = " ".join(
                w for w in re.findall(r"[a-zA-Z]{4,}", (scene.visual_description or "").lower())
                if w not in overlay_noise
            )
            scene_specific_words = _extract_meaningful_words(
                f"{scene.source_text or ''} {visual_clean}",
                max_words=5,
            )
            if scene_specific_words:
                derived.append(" ".join(scene_specific_words))
            subtitle_words = _extract_meaningful_words(scene.subtitle or "", max_words=5)
            if subtitle_words:
                derived.append(" ".join(subtitle_words))

            raw_keywords = _extract_keywords(
                scene.source_text or scene.subtitle or "", fallback=scene.keywords or []
            )
            for kw in raw_keywords:
                phrase = _VISUAL_KEYWORD_MAP.get(kw.lower())
                if phrase:
                    derived.append(phrase)
            if derived:
                candidates.extend(derived)

        if not scene_specific_prepended and not derived:
            role_templates = {
                "payoff_1": [
                    "person typing on laptop writing email",
                    "creator working on laptop desk typing fast",
                    "writing email on computer screen close up",
                ],
                "payoff_2": [
                    "email marketing dashboard analytics screen",
                    "open rate ctr dashboard screen",
                    "website analytics dashboard on laptop",
                ],
                "payoff_3": [
                    "sending invoice payment on laptop screen",
                    "online payment confirmation on phone",
                    "freelancer invoice paid notification",
                ],
            }.get(role)
            if role_templates:
                # Rotating window (2 of 3) by scene index so adjacent same-role scenes
                # get distinct query sets, not merely reordered ones.
                shift = int(getattr(scene, "idx", 0) or 0) % len(role_templates)
                rotated = role_templates[shift:] + role_templates[:shift]
                candidates.extend(rotated[:2])

        if scene_specific_prepended:
            for family in matched_families[:2]:
                candidates.extend(family["queries"][:1])
            scene_specific_words = _extract_meaningful_words(
                f"{scene.source_text or ''} {scene.visual_description or ''}",
                max_words=5,
            )
            if scene_specific_words:
                candidates.append(" ".join(scene_specific_words))
            for kw in _extract_keywords(scene.source_text or "", fallback=scene.keywords or []):
                phrase = _VISUAL_KEYWORD_MAP.get(kw.lower())
                if phrase:
                    candidates.append(phrase)

        part_fallbacks = {
            "body": "specific concept b roll business action",
            "cta": "person success growth achievement",
        }
        candidates.append(part_fallbacks.get(scene.part, "specific concept footage"))
        candidates = candidates[:6]
    
    # ──────────────────────────────────────────────────────────────────────────
    # Dedup and normalize
    # ──────────────────────────────────────────────────────────────────────────
    seen: set = set()
    result: List[str] = []
    for c in candidates:
        cleaned = re.sub(r"\s+", " ", str(c)).strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    
    return result


def _score_clip_quality_for_scene(
    clip_title: str,
    clip_source: str,
    scene_part: str,
    used_clips: set = None,
) -> Tuple[float, str]:
    """
    Simple clip quality scorer for stock footage (Batch 2A).
    
    Returns: (score: 0-100, rejection_reason: "" if accepted)
    
    - Penalize duplicates (same source/title)
    - For hooks: penalize weak/generic clips strongly
    - For body/cta: allow office/professional visuals
    - Always reject dark/abstract/animation
    """
    score = 50.0  # baseline
    rejection = ""
    
    if used_clips is None:
        used_clips = set()
    
    clip_id = f"{clip_source}:{clip_title}"
    
    # ── REJECT: Already used in this video ────────────────────────────────
    if clip_id in used_clips:
        return 0.0, "DUPLICATE_CLIP"
    
    title_lower = clip_title.lower()
    
    # ── HOOK SCENES: Stricter quality rules ─────────────────────────────
    if scene_part == "hook":
        # REJECT: Generic neutral clips (strict for hooks)
        weak_keywords = {
            "office", "professional", "calm", "peaceful", "serene",
            "meeting", "desk job", "workspace", "business casual"
        }
        if any(weak in title_lower for weak in weak_keywords):
            # Exception: allow if ALSO has emotional hint
            if "person" in title_lower or "reaction" in title_lower:
                score += 10  # boost if it has emotional hint
            else:
                return 0.0, "GENERIC_NEUTRAL_FOR_HOOK"
        
        # BOOST: Emotional/reaction clips (strongly)
        emotional = ["shocked", "surprised", "frustrated", "stressed", "reaction", 
                    "emotion", "dramatic", "urgent", "overwhelmed", "confused"]
        emotion_hits = sum(1 for e in emotional if e in title_lower)
        if emotion_hits > 0:
            score += 20 * min(emotion_hits, 2)
        
        # BOOST: Person visible
        if "person" in title_lower:
            score += 15
        
        # PENALIZE: Too slow/calm for hook
        if any(calm in title_lower for calm in ["calm", "peaceful", "serene", "slow"]):
            score -= 30
    
    # ── GENERAL RULES: All scenes ───────────────────────────────────────
    # BOOST: People, action, emotion
    positive = ["person", "people", "action", "movement", "dynamic", "emotion"]
    positive_hits = sum(1 for p in positive if p in title_lower)
    score += 5 * min(positive_hits, 2)
    
    # PENALIZE: Too dark for stock mode
    if "dark" in title_lower or "night" in title_lower:
        score -= 20
    
    # PENALIZE: Abstract/graphics
    if any(abstract in title_lower for abstract in ["abstract", "graphic", "animation", "motion graphics"]):
        score -= 25
    
    # Cap score
    score = max(0.0, min(100.0, score))
    
    return score, rejection


def _log_scene_query_process(
    scene_idx: int,
    scene_part: str,
    candidates: List[str],
    winning_query: str,
    winning_clip_source: str,
    winning_clip_title: str,
    rejected_clips: List[Tuple[str, str]] = None,
) -> None:
    """Log the query selection process for debugging (Batch 2A)"""
    print(f"\n[SCENE {scene_idx}] ({scene_part.upper()})")
    print(f"  Candidates: {candidates}")
    print(f"  Winning query: '{winning_query}'")
    print(f"  Selected clip: {winning_clip_source}/{winning_clip_title}")
    if rejected_clips:
        for rejected_title, reason in rejected_clips[:2]:
            print(f"    Rejected: {rejected_title} ({reason})")


def _split_text_evenly(text: str, chunks: int) -> List[str]:
    chunks = max(1, int(chunks or 1))
    cleaned = _clean_text(text)
    if not cleaned:
        return [""] * chunks

    # Subtitle segmentation fix: split deterministically on explicit step/payoff markers,
    # ensuring each resulting chunk contains ONE idea and doesn't include the next label.
    marker_pattern = re.compile(
        r"\b(?:(?:STEP\s+(?:ONE|TWO|THREE|FOUR|[1-4]))|(?:PAYOFF\s*[1-4]))\b\s*:?\s*",
        re.IGNORECASE,
    )
    markers = list(marker_pattern.finditer(cleaned))
    if markers:
        spans: list[str] = []
        for idx, m in enumerate(markers):
            start = m.start()
            end = markers[idx + 1].start() if idx + 1 < len(markers) else len(cleaned)
            chunk_text = cleaned[start:end].strip()
            if chunk_text:
                spans.append(chunk_text)
        if spans:
            # Ensure punctuation ending for better Whisper alignment.
            norm: list[str] = []
            for s in spans:
                s = s.strip()
                if s and s[-1] not in ".!?":
                    s = s + "."
                norm.append(s)
            # If requested chunks differs, pad/truncate deterministically.
            if len(norm) >= chunks:
                return norm[:chunks]
            return norm + [""] * (chunks - len(norm))

    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", cleaned) if s.strip()]
    if len(sentences) >= chunks:
        out = []
        step = len(sentences) / chunks
        for index in range(chunks):
            start = int(round(index * step))
            end = int(round((index + 1) * step))
            piece = " ".join(sentences[start:end]).strip()
            out.append(piece or sentences[min(start, len(sentences) - 1)])
        return out

    words = cleaned.split()
    if not words:
        return [cleaned] + [""] * (chunks - 1)

    out = []
    step = len(words) / chunks
    for index in range(chunks):
        start = int(round(index * step))
        end = int(round((index + 1) * step))
        piece = " ".join(words[start:end]).strip()
        out.append(piece)
    return [item if item else cleaned for item in out]


def _score_clip_quality_for_scene(
    clip_title: str,
    clip_source: str,
    scene_part: str,
    query: str = "",
    role_label: str = "",
    used_clips: set = None,
    recent_visual_profiles: Optional[List[dict]] = None,
    matched_concepts: Optional[List[dict]] = None,
) -> Tuple[float, str]:
    """Score stock-footage candidates with concept fit and light diversity checks."""
    score = 50.0

    if used_clips is None:
        used_clips = set()
    if recent_visual_profiles is None:
        recent_visual_profiles = []

    clip_id = f"{clip_source}:{clip_title}"
    if clip_id in used_clips:
        return 0.0, "DUPLICATE_CLIP"

    title_lower = clip_title.lower()
    role = (role_label or "").strip().lower()
    archetype = _infer_stock_archetype(query, clip_title, scene_part)
    archetype_key = "tablet" if ("tablet" in str(query or "").lower() or "tablet" in title_lower) else archetype
    environment_family = _infer_environment_family(query, clip_title)
    # Token sets used for deterministic relevance checks.
    query_tokens = {
        token
        for token in re.findall(r"[a-zA-Z0-9']+", str(query or "").lower())
        if token and token not in STOPWORDS
    }
    clip_tokens = {
        token
        for token in re.findall(r"[a-zA-Z0-9']+", str(clip_title or "").lower())
        if token and token not in STOPWORDS
    }
    title_tokens = {
        token
        for token in re.findall(r"[a-zA-Z0-9']+", f"{query} {clip_title}".lower())
        if token not in STOPWORDS
    }
    expected_tokens = {
        token
        for family in (matched_concepts or [])
        for token in re.findall(r"[a-zA-Z0-9']+", f"{family['label']} {' '.join(family['phrases'])}".lower())
        if token not in STOPWORDS
    }
    concept_overlap = _token_overlap_ratio(title_tokens, expected_tokens)

    # Unified token view for scoring when clip titles are numeric IDs (common for stock URLs).
    all_tokens = set(title_tokens) | set(expected_tokens) | set(query_tokens) | set(clip_tokens)

    # Hard reject absurd/off-topic categories unless script/query explicitly implies them.
    # This is a deterministic guardrail to prevent "dinosaur/greenscreen novelty" clips.
    animal_tokens = {
        "dinosaur", "trex", "t-rex", "reptile",
        "cat", "dog", "monkey", "wildlife", "zoo", "pet", "puppy", "kitten",
    }
    novelty_tokens = {"costume", "mascot", "meme", "prank"}
    scenic_tokens = {"sunset", "beach", "ocean", "palm", "nature", "scenic"}
    greenscreen_hits = any(t in title_lower for t in ["green screen", "greenscreen", "chroma key", "chromakey"])
    animal_hits = bool(clip_tokens.intersection(animal_tokens)) or any(tok in title_lower for tok in ["t-rex", "trex"])
    novelty_hits = bool(clip_tokens.intersection(novelty_tokens))
    scenic_hits = bool(clip_tokens.intersection(scenic_tokens)) or any(tok in title_lower for tok in scenic_tokens)

    # Allow if the query or expected concepts explicitly contain the same topic tokens.
    allow_absurd = bool((query_tokens | expected_tokens).intersection(animal_tokens | novelty_tokens)) or any(
        t in str(query or "").lower() for t in ["green screen", "greenscreen", "chroma key", "chromakey"]
    )
    # NOTE: clip_title often contains only numeric IDs; primary scenic rejection happens at search-time
    # using API metadata/tags. Still keep this as a backstop if keywords appear.
    if scenic_hits and not bool((query_tokens | expected_tokens).intersection(scenic_tokens)):
        return 0.0, "OFFTOPIC_SCENIC"
    if (greenscreen_hits or animal_hits or novelty_hits) and not allow_absurd:
        if greenscreen_hits:
            return 0.0, "GREENSCREEN_MISMATCH"
        if animal_hits:
            return 0.0, "OFFTOPIC_ANIMAL"
        return 0.0, "OFFTOPIC_NOVELTY"

    # Business/info coherence: if the scene expects business visuals and overlap is weak,
    # require at least one concrete business object token in the clip title/query.
    business_signal = {
        "creator", "workflow", "editing", "edit", "editor", "timeline", "video",
        "laptop", "computer", "screen", "phone", "website", "template",
        "dashboard", "analytics", "metrics", "graph", "chart", "spreadsheet",
        "email", "newsletter", "subscribers", "subscriber", "open", "rate", "ctr", "reach",
        "marketing", "product", "listing", "listings", "sales", "downloads", "promo",
    }
    business_objects = {
        "laptop", "computer", "screen", "dashboard", "analytics", "phone",
        "editing", "editor", "timeline", "spreadsheet", "email", "website", "template",
        "typing", "invoice",
    }
    business_expected = bool((expected_tokens | query_tokens).intersection(business_signal))
    has_business_object = bool((clip_tokens | query_tokens).intersection(business_objects))
    tool_workflow_expected = bool(
        (query_tokens | expected_tokens).intersection(
            {
                "chatgpt", "perplexity", "research", "writing", "writer", "outline", "outlines",
                "canva", "design", "designer", "thumbnail", "thumbnails", "template", "mockup",
                "editing", "edit", "editor", "timeline", "video", "captions", "capcut",
                "dashboard", "analytics", "screen", "website", "interface", "ui",
            }
        )
    )
    # Strict business object rule (approved): if overlap is zero and no business object, reject.
    if business_expected and concept_overlap <= 0.0 and not has_business_object:
        return 0.0, "NO_CONCEPT_AND_NO_BUSINESS_OBJECT"

    if scene_part == "hook":
        # Hook progression guardrail: hook must be reaction/person/interrupt, not charts/tablets.
        hook_reaction_tokens = ["reaction", "shocked", "surprised", "frustrated", "stressed", "overwhelmed", "confused", "face", "person"]
        # IMPORTANT: clip titles are often numeric IDs (especially on Pexels), so use combined tokens
        # (query + expected concepts + any title tokens) instead of only `clip_title` text.
        all_tokens = set(title_tokens) | set(expected_tokens) | set(query_tokens) | set(clip_tokens)
        if archetype_key in {"growth_chart", "email_dashboard", "tablet"} and not any(t in all_tokens for t in hook_reaction_tokens):
            return 0.0, "HOOK_NOT_REACTION"
        pattern = _classify_hook_pattern(query or clip_title)
        intent = _stock_hook_visual_intent(pattern, query or clip_title)
        generic_neutral = {
            "office", "professional", "calm", "peaceful", "serene",
            "meeting", "desk", "workspace", "business casual",
        }
        if any(weak in title_lower for weak in generic_neutral) and not any(
            token in all_tokens
            for token in ["reaction", "frustrated", "shocked", "overwhelmed", "growth", "editing", "dashboard"]
        ):
            return 0.0, "GENERIC_NEUTRAL_FOR_HOOK"
        if environment_family in {"desk_setup", "laptop_closeup", "monitor_ui"}:
            return 0.0, "GENERIC_NEUTRAL_FOR_HOOK"

        intent_keywords = {
            "interrupt": ["stop", "stopping", "rejecting", "closing", "warning", "shocked", "surprised", "reaction"],
            "frustration": ["frustrated", "stressed", "overwhelmed", "confused", "problem", "error", "failing"],
            "proof": ["growth", "metrics", "results", "dashboard", "analytics", "revenue", "subscribers", "sales"],
            "contrast": ["compare", "comparison", "versus", "choice", "wrong", "right", "before", "after"],
            "action": ["editing", "building", "launching", "creating", "typing", "uploading", "working", "fast"],
        }
        hits = sum(1 for token in intent_keywords.get(intent, []) if token in all_tokens)
        if hits:
            score += 14 * min(hits, 2)
        else:
            # If the query explicitly asks for reaction/face, don't penalize for missing title tokens.
            if any(t in all_tokens for t in ["reaction", "shocked", "surprised", "frustrated", "overwhelmed", "stressed"]):
                score += 24
            else:
                score -= 12

        if intent in {"interrupt", "frustration"} and any(calm in title_lower for calm in ["calm", "peaceful", "serene", "slow"]):
            score -= 35

        if intent == "proof" and not any(token in all_tokens for token in ["dashboard", "analytics", "growth", "metrics", "chart"]):
            score -= 15

        if intent == "action" and not any(token in all_tokens for token in ["editing", "building", "creating", "typing", "launching", "working"]):
            score -= 10

    positive = ["person", "people", "action", "movement", "dynamic", "emotion"]
    score += 5 * min(sum(1 for token in positive if token in all_tokens), 2)

    if "dark" in title_lower or "night" in title_lower:
        score -= 20

    if archetype == "abstract_graphics":
        if scene_part == "hook":
            return 0.0, "ABSTRACT_GRAPHICS"
        if scene_part == "body":
            score -= 28
            if concept_overlap <= 0.0:
                return 0.0, "ABSTRACT_GRAPHICS"
        else:
            score -= 8

    if tool_workflow_expected:
        abstract_filler_tokens = {"waveform", "ambient", "background", "glow", "abstract", "graphic", "animation", "monitor"}
        abstract_hits = len(all_tokens.intersection(abstract_filler_tokens))
        if environment_family == "monitor_ui" and not has_business_object:
            score -= 20
        if abstract_hits:
            score -= 12 * min(abstract_hits, 2)
        if archetype == "abstract_graphics":
            return 0.0, "ABSTRACT_GRAPHICS"

    if matched_concepts:
        if concept_overlap <= 0.0:
            if scene_part == "hook":
                # Hook exception: if the query itself is explicitly reaction/interrupt oriented,
                # don't hard-reject due to concept mismatch (clip titles are often numeric IDs).
                hook_ok = bool(set(query_tokens).intersection({"reaction", "shocked", "surprised", "frustrated", "stressed", "overwhelmed", "stop"}))
                if not hook_ok:
                    return 0.0, "WEAK_CONCEPT_MATCH"
                score -= 10
            if scene_part == "body":
                if archetype in {"generic_office", "desk_typing", "meeting_room"}:
                    return 0.0, "WEAK_CONCEPT_MATCH"
                score -= 18
            else:
                score -= 6
        elif concept_overlap < 0.2:
            if scene_part == "hook":
                score -= 18
            elif scene_part == "body":
                score -= 8
            else:
                score -= 3

    for index, previous in enumerate(recent_visual_profiles[:2]):
        overlap_ratio = _token_overlap_ratio(title_tokens, previous.get("tokens", set()))
        same_archetype = archetype_key == previous.get("archetype")
        same_environment = environment_family == previous.get("environment_family")
        is_adjacent = index == 0

        hard_environment_reject = {"desk_setup", "laptop_closeup", "monitor_ui"}
        if same_environment and is_adjacent and environment_family in hard_environment_reject:
            return 0.0, "REPEATED_ENVIRONMENT_ADJACENT"

        # Hard reject consecutive repeats for high-risk archetypes.
        repeat_reject = {"growth_chart", "tablet", "email_dashboard", "generic_office", "desk_typing"}
        if same_archetype and is_adjacent and archetype_key in repeat_reject:
            return 0.0, "REPEATED_ARCHETYPE_ADJACENT"

        if same_archetype and archetype == "desk_typing" and scene_part in {"hook", "body"}:
            return 0.0, "REPEATED_DESK_TYPING"
        if same_archetype and archetype == "generic_office" and scene_part in {"hook", "body"}:
            return 0.0, "REPEATED_GENERIC_OFFICE"
        if same_archetype and is_adjacent and scene_part == "hook":
            return 0.0, "SIMILAR_ARCHETYPE_ADJACENT"
        if same_archetype and is_adjacent and scene_part == "body" and archetype in {"meeting_room", "desk_typing", "generic_office"}:
            return 0.0, "SIMILAR_ARCHETYPE_ADJACENT"
        if same_archetype:
            score -= 18 if is_adjacent else 10
        if same_environment:
            score -= 14 if is_adjacent else 6
        if overlap_ratio >= 0.7 and scene_part in {"hook", "body"}:
            return 0.0, "HIGH_TOKEN_OVERLAP_WITH_PREV"
        if overlap_ratio >= 0.45:
            score -= 12 if is_adjacent else 6

    # Role-based progression enforcement (deterministic).
    # These are "must include" token families; if not present, reject to force searching the next candidate.
    all_tokens = set(title_tokens) | set(expected_tokens) | set(query_tokens) | set(clip_tokens)
    def _has_any(tokens: list[str]) -> bool:
        return any(t in all_tokens for t in tokens)

    tool_action_override_tokens = {
        "chatgpt", "perplexity", "research", "writing", "writer", "outline", "outlines",
        "canva", "design", "designer", "thumbnail", "thumbnails", "template", "mockup",
        "editing", "edit", "editor", "timeline", "video", "captions", "capcut",
    }
    role_override = bool((query_tokens | expected_tokens).intersection(tool_action_override_tokens))

    if role in {"payoff_1"}:
        if not (has_business_object and _has_any(["typing", "write", "writing", "edit", "editing", "working", "laptop", "computer"])):
            return 0.0, "ROLE_EXPECT_ACTION_WORK"
    elif role in {"payoff_2"}:
        if not role_override and not _has_any(["dashboard", "analytics", "email", "website", "spreadsheet", "screen", "interface", "ui"]):
            return 0.0, "ROLE_EXPECT_INTERFACE"
    elif role in {"payoff_3"}:
        if not role_override and not _has_any(["invoice", "payment", "paid", "money", "cash", "revenue", "sales", "subscribers", "clicks", "ctr", "results", "growth", "upfront"]):
            return 0.0, "ROLE_EXPECT_RESULT_PAYMENT"
    elif role in {"cta"}:
        if not _has_any(["phone", "mobile", "scroll", "scrolling", "tap", "tapping", "follow", "creator", "posting", "post"]):
            return 0.0, "ROLE_EXPECT_CTA_ACTION"

    score = max(0.0, min(100.0, score))

    # Minimum score rule (approved): MIN_SCORE = 45 across scenes.
    MIN_SCORE = 45.0
    if role_override and has_business_object and scene_part == "body":
        MIN_SCORE = 38.0
    if score < MIN_SCORE:
        return score, f"LOW_SCORE_{int(MIN_SCORE)}"

    return score, ""


def _log_scene_query_process(
    scene_idx: int,
    scene_part: str,
    candidates: List[str],
    winning_query: str,
    winning_clip_source: str,
    winning_clip_title: str,
    winning_profile: Optional[dict] = None,
    rejected_clips: List[Tuple[str, str]] = None,
) -> None:
    """Log the query selection process for debugging."""
    print(f"\n[SCENE {scene_idx}] ({scene_part.upper()})")
    print(f"  Candidates: {candidates}")
    print(f"  Winning query: '{winning_query}'")
    print(f"  Selected clip: {winning_clip_source}/{winning_clip_title}")
    if winning_profile:
        print(
            "  Profile: "
            f"archetype={winning_profile.get('archetype')} "
            f"environment_family={winning_profile.get('environment_family')} "
            f"concepts={winning_profile.get('matched_concepts')} "
            f"tokens={sorted(list(winning_profile.get('tokens', set())))[:6]}"
        )
    if rejected_clips:
        for rejected_title, reason in rejected_clips[:3]:
            print(f"    Rejected: {rejected_title} ({reason})")


def resolve_duration_seconds(parts: ScriptParts, requested_seconds: Optional[int] = None) -> int:
    requested = int(requested_seconds or 0)

    full_text = " ".join([parts.hook or "", parts.body or "", parts.cta or ""]).strip()
    word_count = len(re.findall(r"\b\w+\b", full_text))

    estimated = int(math.ceil(word_count / 2.2)) + 2 if word_count > 0 else 10
    baseline = max(10, requested if requested > 0 else 12)
    resolved = max(baseline, estimated)

    return max(10, min(45, resolved))


def build_scene_plan(parts: ScriptParts, duration_seconds: int = 12, stock_mode: bool = False) -> List[ScenePlan]:
    total = float(max(10, min(45, int(duration_seconds or 12))))

    # Role-aware pacing: deterministic beat structure for retention.
    # NOTE: timing is decided here (planning layer) and must not be rewritten later.
    hook_d = min(2.4, max(2.0, total * 0.18))
    cta_d = min(2.5, max(2.0, total * 0.18))
    body_d = max(0.0, total - hook_d - cta_d)

    body_scene_count = max(1, min(8, int(round(body_d / 2.8))))

    # If body contains explicit step/payoff markers, prefer one scene per marker for coherence.
    marker_hits = re.findall(
        r"\b(?:STEP\s+(?:ONE|TWO|THREE|FOUR|[1-4])|PAYOFF\s*[1-4])\b",
        parts.body or "",
        flags=re.IGNORECASE,
    )
    if marker_hits:
        body_scene_count = max(1, min(6, len(marker_hits)))

    # Deterministic payoff role assignment:
    # - first body -> payoff_1
    # - middle bodies -> payoff_2
    # - last body -> payoff_3
    # Special cases:
    # - 1 body: payoff_2
    # - 2 bodies: payoff_1, payoff_3
    body_roles: list[str] = []
    if body_scene_count == 1:
        body_roles = ["payoff_2"]
    elif body_scene_count == 2:
        body_roles = ["payoff_1", "payoff_3"]
    else:
        body_roles = ["payoff_1"] + ["payoff_2"] * (body_scene_count - 2) + ["payoff_3"]

    # Base durations per role, then normalize to body_d with deterministic clamp + redistribution.
    base_by_role = {"payoff_1": 2.7, "payoff_2": 2.4, "payoff_3": 2.1}
    # Allow body beats to fill the requested duration while staying snappy.
    # These bounds also avoid spilling leftover time into an overlong CTA.
    bounds_by_role = {
        "payoff_1": (2.0, 3.5),
        "payoff_2": (2.0, 3.5),
        "payoff_3": (1.8, 3.2),
    }
    base_sum = sum(base_by_role[r] for r in body_roles) or 1.0
    scale = (body_d / base_sum) if body_d > 0 else 1.0
    body_durations = [base_by_role[r] * scale for r in body_roles]

    # Clamp to bounds.
    for i, role in enumerate(body_roles):
        lo, hi = bounds_by_role[role]
        body_durations[i] = max(lo, min(hi, body_durations[i]))

    # Redistribute leftover seconds deterministically (0.05s ticks) within bounds.
    def _redistribute(delta: float) -> None:
        nonlocal body_durations
        step = 0.05
        if abs(delta) < 0.01:
            return
        # Prefer extending payoff_2 (clarity), then payoff_1, then payoff_3.
        priority = ["payoff_2", "payoff_1", "payoff_3"]
        # Use scene order to keep deterministic.
        indices_by_role = {r: [i for i, rr in enumerate(body_roles) if rr == r] for r in priority}

        guard = 0
        while abs(delta) >= 0.01 and guard < 5000:
            guard += 1
            changed = False
            for role in priority:
                lo, hi = bounds_by_role[role]
                for i in indices_by_role.get(role, []):
                    if delta > 0:
                        if body_durations[i] + step <= hi + 1e-6:
                            body_durations[i] += step
                            delta -= step
                            changed = True
                    else:
                        if body_durations[i] - step >= lo - 1e-6:
                            body_durations[i] -= step
                            delta += step
                            changed = True
                    if abs(delta) < 0.01:
                        return
            if not changed:
                return

    _redistribute(body_d - sum(body_durations))

    # Build scene ranges with role labels.
    ranges: list[tuple[str, str, float, float]] = []
    t = 0.0
    ranges.append(("hook", "hook", t, min(total, t + hook_d)))
    t = ranges[-1][3]
    for i in range(body_scene_count):
        role = body_roles[i]
        dur = body_durations[i] if i < len(body_durations) else (body_d / max(1, body_scene_count))
        start = t
        end = min(total, start + dur)
        ranges.append(("body", role, start, end))
        t = end
    # CTA absorbs any rounding drift to end exactly on `total`.
    ranges.append(("cta", "cta", t, total))

    body_chunks = _split_text_evenly(parts.body, body_scene_count)
    body_index = 0

    scenes: List[ScenePlan] = []
    for index, (part, role, start, end) in enumerate(ranges, start=1):
        if part == "hook":
            txt = parts.hook or "Watch this!"
            if stock_mode:
                hook_pattern = _classify_hook_pattern(parts.hook or "")
                hook_display = _stock_hook_text(parts.hook or "", hook_pattern)
                hook_intent = _stock_hook_visual_intent(hook_pattern, parts.hook or "")
                object_tokens = _extract_hook_objects(parts.hook or "", max_words=3)
                object_phrase = " ".join(tok.lower() for tok in object_tokens[:3]) if object_tokens else "creator workflow"
                visual = _stock_hook_visual_description(hook_intent, object_phrase)
                subtitle = txt or ""
                on_screen_text = hook_display or subtitle
            else:
                visual = "high emotion reaction or bold symbolic opening stock footage matching the hook"
                subtitle = txt or ""
                on_screen_text = subtitle
            energy = "urgency"
            fallback = ["attention", "speed", "notification", "abstract"]
        elif part == "body":
            txt = body_chunks[min(body_index, len(body_chunks) - 1)] if body_chunks else parts.body
            body_index += 1
            if stock_mode:
                lower = (txt or "").lower()
                moneyish = any(
                    token in lower
                    for token in [
                        "$",
                        "charge",
                        "charged",
                        "invoice",
                        "payment",
                        "paid",
                        "upfront",
                        "deliver",
                        "delivered",
                        "hours",
                        "hour",
                        "24",
                    ]
                )
                dashboardish = any(
                    token in lower
                    for token in [
                        "dashboard",
                        "analytics",
                        "metrics",
                        "growth",
                        "graph",
                        "chart",
                        "subscriber",
                        "subscribers",
                        "newsletter",
                        "email",
                        "open rate",
                        "ctr",
                        "reach",
                        "revenue",
                        "sales",
                        "listing",
                        "listings",
                        "downloads",
                    ]
                )
                infoish = any(token in lower for token in ["why", "because", "means", "myth", "truth", "rule", "mistake", "wrong"])
                if moneyish:
                    visual = "freelancer invoice payment on laptop screen, money transfer, client deal close up, high contrast"
                elif dashboardish:
                    visual = "clean dashboard mockup showing key business metrics (subscribers, growth, sales), high contrast"
                elif infoish:
                    visual = "bold info card with key idea in large readable text, high contrast, minimal distractions"
                else:
                    visual = "specific concept stock footage illustrating the body idea, avoid generic office visuals"
            else:
                visual = "specific concept stock footage illustrating the body idea, avoid generic office visuals"
            energy = "curiosity"
            fallback = ["workflow", "process", "automation", "business"]
            subtitle = txt
            on_screen_text = subtitle
        else:
            txt = parts.cta or "Follow for more!"
            if stock_mode:
                visual = "clean CTA card with big readable call to action text, high contrast"
            else:
                visual = "clear success, decision, or call to action ending stock footage"
            energy = "confidence"
            fallback = ["growth", "success", "goal", "minimal"]
            subtitle = txt or ""
            # Display-only CTA strengthening; spoken subtitle stays immutable.
            on_screen_text = _stock_cta_display_text(subtitle or "")

        scene_obj = ScenePlan(
            idx=index,
            start=round(start, 2),
            end=round(end, 2),
            part=part,
            source_text=txt,
            subtitle=subtitle,
            visual_description=visual,
            keywords=_extract_keywords(txt, fallback),
            energy=energy,
        )
        setattr(scene_obj, "role_label", str(role))
        # Sidecar field for display-only text (never used for captions).
        setattr(scene_obj, "on_screen_text", _clean_text(on_screen_text or subtitle))
        scenes.append(scene_obj)

        try:
            d = float(scene_obj.end) - float(scene_obj.start)
        except Exception:
            d = float(max(0.0, end - start))
        print(
            "[RETENTION] "
            f"scene={scene_obj.idx} role={getattr(scene_obj, 'role_label', '')} "
            f"start={scene_obj.start:.2f} end={scene_obj.end:.2f} duration={d:.2f}"
        )

    return scenes


def _cache_path(url: str) -> Path:
    digest = hashlib.md5(url.encode("utf-8")).hexdigest()
    return CACHE_DIR / f"{digest}.mp4"


def _stock_proxy_url() -> Optional[str]:
    """Proxy for stock API/download traffic, from the environment.

    ``STOCK_HTTPS_PROXY`` overrides; otherwise the standard proxy vars.
    None on a normal laptop (direct connection, today's behavior).
    """
    for name in (
        "STOCK_HTTPS_PROXY",
        "HTTPS_PROXY",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
        "HTTP_PROXY",
        "http_proxy",
    ):
        value = os.getenv(name, "").strip()
        if value:
            return value
    return None


def _stock_http_client(timeout=30.0, follow_redirects: bool = False) -> httpx.AsyncClient:
    """HTTP client for stock search + clip downloads.

    ``trust_env=False`` always: httpx parsing the process proxy env at
    construction raises InvalidURL on a bracketed-IPv6 NO_PROXY entry
    (e.g. "[::1]") before any request (L2 fix). The proxy is therefore
    passed explicitly from the environment instead — on a machine
    behind an egress proxy (this VM) direct connections die with
    WRONG_VERSION_NUMBER, while a laptop with no proxy vars keeps the
    direct local-first behavior. ``SSL_CERT_FILE`` (the egress CA
    bundle) is honored for verification when present; verification is
    never disabled.
    """
    verify: object = True
    ca_bundle = os.getenv("SSL_CERT_FILE", "").strip()
    if ca_bundle and os.path.isfile(ca_bundle):
        verify = ca_bundle
    return httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=follow_redirects,
        trust_env=False,
        proxy=_stock_proxy_url(),
        verify=verify,
    )


async def _download_file(url: str, destination: Path, client: httpx.AsyncClient):
    destination.parent.mkdir(parents=True, exist_ok=True)
    cache_path = _cache_path(url)
    if cache_path.exists():
        shutil.copyfile(cache_path, destination)
        return

    response = await client.get(url)
    response.raise_for_status()
    content_type = (response.headers.get("content-type") or "").lower()
    if content_type and "video" not in content_type and not str(url).lower().endswith(".mp4"):
        raise RuntimeError("Provided clip URL did not return a video file.")

    cache_path.write_bytes(response.content)
    shutil.copyfile(cache_path, destination)


async def _search_pexels_video(query: str, min_duration: float = 2.0, client: Optional[httpx.AsyncClient] = None) -> Optional[str]:
    # Return cached result if still fresh
    _cached = _pexels_search_cache.get(query)
    if _cached and _time_mod.time() < _cached[0]:
        return _cached[1]

    api_key = os.getenv("PEXELS_API_KEY", "").strip()
    if not api_key:
        return None

    headers = {"Authorization": api_key}
    params = {
        "query": query,
        "per_page": 12,
        "orientation": "portrait",
        "size": "small",
    }
    close_client = client is None
    api_client = client or _stock_http_client(timeout=30.0)
    try:
        res = await api_client.get("https://api.pexels.com/v1/videos/search", headers=headers, params=params)
        res.raise_for_status()
        videos = res.json().get("videos", [])
    finally:
        if close_client:
            await api_client.aclose()

    if not videos:
        return None

    candidate = None
    best_score = float("inf")
    target_area = FAST_TARGET_W * FAST_TARGET_H
    query_tokens = _semantic_tokens(query)
    # IMPORTANT: Pexels video search results do not reliably include rich tag text in this payload.
    # A strict token-overlap gate here can accidentally filter *everything* and cause stock-mode failures.
    # Keep default permissive and rely on downstream clip scoring/rejection for relevance.
    strict_relevance = os.getenv("STRICT_SCENE_RELEVANCE", "0") == "1"
    min_overlap = max(0, _env_int("SCENE_RELEVANCE_MIN_OVERLAP", "0"))
    learning_intent = bool(query_tokens.intersection({"learn", "learning", "beginner", "guide", "tutorial", "master", "prompt", "course", "study"}))
    off_topic_tokens = {"traffic", "highway", "city", "road", "car", "street", "bridge", "building", "night", "skyline"}
    # Hard irrelevant rejection (deterministic) using Pexels `video.url` slug tokens.
    scenic_tokens = {"sunset", "beach", "ocean", "palm", "nature", "scenic"}
    animal_tokens = {"dinosaur", "trex", "t-rex", "cat", "dog", "monkey", "wildlife", "zoo", "pet"}
    greenscreen_tokens = {"greenscreen", "green", "screen", "chroma", "chromakey", "key"}
    for video in videos:
        if float(video.get("duration", 0) or 0) < min_duration:
            continue
        meta_blob = " ".join([
            str(video.get("url", "")),
            str((video.get("user") or {}).get("name", "")),
        ])
        meta_tokens = _semantic_tokens(meta_blob)
        if meta_tokens:
            if meta_tokens.intersection(scenic_tokens) and not query_tokens.intersection(scenic_tokens):
                continue
            if meta_tokens.intersection(animal_tokens) and not query_tokens.intersection(animal_tokens):
                continue
            if ("greenscreen" in meta_tokens or ("chroma" in meta_tokens and "key" in meta_tokens)) and not query_tokens.intersection({"greenscreen", "chroma", "chromakey"}):
                continue
        overlap_count = len(query_tokens.intersection(meta_tokens)) if query_tokens and meta_tokens else 0
        if strict_relevance and query_tokens and meta_tokens and overlap_count < min_overlap:
            continue
        off_topic_overlap = len(meta_tokens.intersection(off_topic_tokens)) if meta_tokens else 0
        for vf in video.get("video_files", []):
            if vf.get("file_type") != "video/mp4":
                continue
            width = int(vf.get("width") or 0)
            height = int(vf.get("height") or 0)
            if width == 0 or height == 0:
                continue
            area = width * height
            portrait_penalty = 0 if height >= width else 500000
            size_penalty = abs(area - target_area)
            oversize_penalty = max(0, area - int(target_area * 1.2))
            relevance_bonus = overlap_count * 250000
            intent_penalty = (off_topic_overlap * 180000) if learning_intent else 0
            score = portrait_penalty + size_penalty + oversize_penalty + intent_penalty - relevance_bonus
            if score < best_score:
                best_score = score
                candidate = vf.get("link")

    _pexels_search_cache[query] = (_time_mod.time() + _SEARCH_CACHE_TTL, candidate)
    return candidate


async def _search_pixabay_video(query: str, min_duration: float = 2.0, client: Optional[httpx.AsyncClient] = None) -> Optional[str]:
    _cached = _pixabay_search_cache.get(query)
    if _cached and _time_mod.time() < _cached[0]:
        return _cached[1]

    api_key = os.getenv("PIXABAY_API_KEY", "").strip()
    if not api_key:
        return None

    params = {
        "key": api_key,
        "q": query,
        "per_page": 15,
        "safesearch": "true",
        "order": "popular",
    }
    close_client = client is None
    api_client = client or _stock_http_client(timeout=30.0)
    try:
        res = await api_client.get("https://pixabay.com/api/videos/", params=params)
        res.raise_for_status()
        hits = res.json().get("hits", [])
    finally:
        if close_client:
            await api_client.aclose()

    if not hits:
        return None

    query_tokens = _semantic_tokens(query)
    # Default permissive; downstream clip scoring handles quality/relevance.
    strict_relevance = os.getenv("STRICT_SCENE_RELEVANCE", "0") == "1"
    min_overlap = max(0, _env_int("SCENE_RELEVANCE_MIN_OVERLAP", "0"))

    best_url = None
    best_score = float("inf")
    target_area = FAST_TARGET_W * FAST_TARGET_H
    scenic_tokens = {"sunset", "beach", "ocean", "palm", "nature", "scenic"}
    animal_tokens = {"dinosaur", "trex", "t-rex", "cat", "dog", "monkey", "wildlife", "zoo", "pet"}
    greenscreen_tokens = {"greenscreen", "green", "screen", "chroma", "chromakey", "key"}
    for hit in hits:
        if float(hit.get("duration", 0) or 0) < min_duration:
            continue
        videos = hit.get("videos", {})
        tag_tokens_all = set(re.findall(r"[a-zA-Z]{3,}", str(hit.get("tags", "")).lower()))
        if tag_tokens_all.intersection(scenic_tokens) and not query_tokens.intersection(scenic_tokens):
            continue
        if tag_tokens_all.intersection(animal_tokens) and not query_tokens.intersection(animal_tokens):
            continue
        if ("greenscreen" in tag_tokens_all or ("chroma" in tag_tokens_all and "key" in tag_tokens_all)) and not query_tokens.intersection({"greenscreen", "chroma", "chromakey"}):
            continue
        for key in ("tiny", "small", "medium", "large"):
            v = videos.get(key) or {}
            url = v.get("url")
            if not url:
                continue
            width = int(v.get("width") or 0)
            height = int(v.get("height") or 0)
            if width == 0 or height == 0:
                continue
            area = width * height
            portrait_penalty = 0 if height >= width else 500000
            size_penalty = abs(area - target_area)
            oversize_penalty = max(0, area - int(target_area * 1.2))
            tag_tokens = set(re.findall(r"[a-zA-Z]{4,}", str(hit.get("tags", "")).lower()))
            overlap_count = len(query_tokens.intersection(tag_tokens)) if query_tokens else 0
            if strict_relevance and query_tokens and overlap_count < min_overlap:
                continue
            relevance_bonus = overlap_count * 250000
            score = portrait_penalty + size_penalty + oversize_penalty - relevance_bonus
            if score < best_score:
                best_score = score
                best_url = url

    _pixabay_search_cache[query] = (_time_mod.time() + _SEARCH_CACHE_TTL, best_url)
    return best_url


def get_hybrid_scene_strategy(scenes: List[ScenePlan], available_credits: float) -> Tuple[List[ScenePlan], float]:
    """
    Smart visual-importance-based Runway allocation.

    Each scene is scored heuristically (zero API cost) and assigned the
    optimal RunwayML model:
      hook / score ≥ 8  → gen4.5   (12 cr/s)
      score 5-7         → gen4_turbo (5 cr/s)
      score < 5         → stock footage (0 cr)

    Budget is tracked cumulatively; when credits run low the strategy
    transparently falls back to cheaper models then stock.
    """
    from utils.visual_scoring import score_scene_heuristic, select_runway_model

    credits_budget = max(0.0, float(available_credits) * 0.70)
    credits_remaining = credits_budget
    credits_used = 0.0

    for idx, scene in enumerate(scenes):
        duration = max(1.0, float(scene.end - scene.start))

        # Score this scene
        result = score_scene_heuristic(
            scene_text=scene.source_text or scene.subtitle or "",
            scene_type=scene.part,
            scene_index=idx,
        )
        scene.visual_score = result.score

        if result.use_runway:
            model, rate = select_runway_model(
                scene_type=scene.part,
                visual_score=result.score,
                budget_remaining=credits_remaining,
                duration=duration,
            )
        else:
            model, rate = None, 0

        if model:
            # Billed per second — rate is credits/second from RUNWAY_CREDITS_PER_SECOND
            scene_credits = round(duration * rate, 2)
            use_runway = True
            scene.runway_model = model
            reason = f"Score {result.score}/10 → {model} | {result.reasoning}"
        else:
            scene_credits = 0.0
            use_runway = False
            scene.runway_model = None
            reason = f"Score {result.score}/10 → stock | {result.reasoning}"

        scene.use_runway = use_runway
        scene.credits_cost = scene_credits
        scene.allocation_reason = reason
        # Also set enhanced visual_description if scoring produced one
        if result.visual_prompt:
            scene.visual_description = result.visual_prompt

        if use_runway:
            credits_used += scene_credits
            credits_remaining -= scene_credits

    return scenes, round(credits_used, 2)


async def fetch_scene_clips(scenes: List[ScenePlan], run_id: str, mode: str = None, available_credits: float = 750.0, runway_model: str = None, max_scenes: int = None) -> List[ScenePlan]:

    import functools
    import random
    from moviepy.editor import VideoFileClip

    # --- PATCH: Add mode for AI animation (RunwayML) or stock footage ---
    # mode: "stock" (default), "ai" (RunwayML), or "auto" (try AI, fallback to stock)
    if mode is None:
        mode = os.getenv("VIDEO_SCENE_MODE", "stock")
    # Accept both 'auto' and 'hybrid' as hybrid mode
    if mode == 'hybrid':
        mode = 'auto'
    # max_scenes param overrides env (sent by frontend based on scene_mode selection)
    max_ai_scenes = max_scenes if max_scenes is not None else _env_int("RUNWAYML_MAX_SCENES", "2")  # hard cap for explicit AI mode
    ai_used = 0
    ai_used_lock = asyncio.Lock()

    if mode in ("auto", "hybrid"):
        scenes, est_credits = get_hybrid_scene_strategy(scenes, available_credits)
        planned_ai = sum(1 for s in scenes if s.use_runway)
        print(f"[HYBRID] Strategy: {planned_ai} Runway scenes, est credits: {est_credits}")
    else:
        for scene in scenes:
            scene.use_runway = mode == "ai"
            # Honest cost estimate: billed per second (see RUNWAY_CREDITS_PER_SECOND)
            est_model = scene.runway_model or runway_model or "gen4.5"
            scene.credits_cost = runway_credits_for(est_model, scene.end - scene.start) if scene.use_runway else 0.0
            scene.allocation_reason = "FULL AI MODE" if scene.use_runway else "STOCK MODE"

    experimental_mixed_media_enabled = os.getenv("ENABLE_EXPERIMENTAL_MIXED_MEDIA", "0") == "1"
    if mode == "stock":
        print(f"[MIXED_MEDIA] experimental_mixed_media_enabled={'true' if experimental_mixed_media_enabled else 'false'}")

    asset_strategy: Optional[dict[int, dict]] = None
    stock_video_scenes = scenes
    if mode == "stock" and experimental_mixed_media_enabled:
        asset_strategy = _apply_scene_asset_strategy(scenes)
        stock_video_scenes = [
            s
            for s in scenes
            if (asset_strategy.get(int(s.idx), {}) if asset_strategy else {}).get("asset_type", "stock_video") == "stock_video"
        ]
    needs_search = any(not scene.clip_url for scene in stock_video_scenes)
    if needs_search and mode == "stock" and not os.getenv("PEXELS_API_KEY") and not os.getenv("PIXABAY_API_KEY"):
        raise RuntimeError("Set PEXELS_API_KEY or PIXABAY_API_KEY in backend environment.")

    timeout = httpx.Timeout(60.0, connect=10.0)

    import traceback
    async with _stock_http_client(
        timeout=timeout, follow_redirects=True
    ) as client:
        sem = asyncio.Semaphore(1 if mode in ("stock", "local_video") else 4)
        used_clips: set = set()  # Track used clips to avoid duplicates (Batch 2A)
        recent_visual_profiles: List[dict] = []
        # NOTE: No cross-scene clip reuse fallbacks. If a scene cannot find a match, we fail.
        # (Hook must never reuse another scene's clip.)

        async def _is_valid_video(path, scene_part: str = "body"):
            try:
                clip = VideoFileClip(str(path))
                if not hasattr(clip, 'duration') or clip.duration is None or clip.duration <= 0:
                    return False
                try:
                    _ = clip.get_frame(0)
                except Exception:
                    return False
                clip.close()
                part = (scene_part or "body").lower()
                # Stricter brightness floor for hook/cta; looser for body.
                min_luma_default = "32" if part in {"hook", "cta"} else "26"
                min_luma = _env_float("STOCK_MIN_LUMA", min_luma_default)
                sample_luma = _sample_video_luma(Path(path), sample_points=[0.15, 0.35])
                if sample_luma < min_luma:
                    print(f"[FETCH] Rejecting dark clip {path} (luma={sample_luma:.1f} < {min_luma})")
                    return False
                return True
            except Exception:
                print(f"[DEBUG] Exception in _is_valid_video for {path}:")
                traceback.print_exc()
                return False

        async def _fetch_one(scene: ScenePlan):
            nonlocal ai_used
            async with sem:
                duration = max(1.6, scene.end - scene.start)
                # --- Local-video path (Phase 3, Gate 8) ---
                # mode="local_video": a scene routed to local-video
                # generates its clip here instead of fetching stock
                # or calling Runway. Only short scenes (<= 5s) are
                # generated — a longer scene falls through to the
                # stock path below. A failed or refused generation
                # also falls through to stock (logged), never a
                # crash: the router already falls back to the
                # motion-plate proposal for the same failure, and
                # this fetch must always reach a decision per scene.
                if mode == "local_video" and (
                    getattr(scene, "asset_source", "") or ""
                ) == "local-video":
                    from utils import local_video

                    scene_duration = max(1.0, scene.end - scene.start)
                    if scene_duration <= local_video.MAX_SCENE_DURATION_S:
                        try:
                            prompt = (
                                scene.visual_description
                                or scene.subtitle
                                or "cinematic animation"
                            )
                            clip = await asyncio.to_thread(
                                local_video.generate_video,
                                prompt,
                                scene_idx=int(scene.idx),
                                run_id=run_id,
                            )
                            local_video.validate_clip(clip)
                            scene.clip_path = str(clip)
                            print(
                                f"[LOCAL_VIDEO] Wan clip generated for "
                                f"scene {scene.idx}"
                            )
                            return
                        except Exception as e:
                            print(
                                f"[LOCAL_VIDEO] generation failed for scene "
                                f"{scene.idx}: {e} (falling back to stock)"
                            )
                            traceback.print_exc()
                    else:
                        print(
                            f"[LOCAL_VIDEO] scene {scene.idx} is "
                            f"{scene_duration:.1f}s — over the "
                            f"{local_video.MAX_SCENE_DURATION_S:.0f}s "
                            "cap, falling back to stock"
                        )
                ai_out_path = RAW_DIR / f"{run_id}_scene_{scene.idx}_ai.mp4"
                stock_out_path = RAW_DIR / f"{run_id}_scene_{scene.idx}_stock.mp4"
                # --- AI Animation path ---
                should_try_ai = mode == "ai" or (mode in ("auto", "hybrid") and scene.use_runway)
                async with ai_used_lock:
                    can_use_ai = should_try_ai and (mode == "ai" or ai_used < max_ai_scenes)
                    if can_use_ai and mode != "ai":
                        ai_used += 1  # reserve the slot before releasing the lock
                if can_use_ai:
                    try:
                        prompt = scene.visual_description or scene.subtitle or "cinematic animation"
                        # Per-scene model from visual scoring; fall back to request-level override
                        effective_model = scene.runway_model or runway_model
                        try:
                            await asyncio.to_thread(
                                fetch_runwayml_clip, prompt, ai_out_path, int(duration*12), None, "cinematic", effective_model
                            )
                            if mode == "ai":
                                async with ai_used_lock:
                                    ai_used += 1
                            if await _is_valid_video(ai_out_path, scene_part=scene.part):
                                scene.clip_path = str(ai_out_path)
                                print(f"[AI] RunwayML {effective_model} generated for scene {scene.idx} (score={scene.visual_score})")
                                return
                        except RunwayMLQuotaError as e:
                            print(f"[AI] RunwayML quota/credits issue for scene {scene.idx}: {e}. Falling back to stock.")
                        except Exception as e:
                            print(f"[AI] RunwayML failed for scene {scene.idx}: {e}")
                            traceback.print_exc()
                    except Exception as e:
                        print(f"[AI] Error: {e}")
                        traceback.print_exc()

                scene_intent = ""
                scene_asset_type = "stock_video"
                if mode == "stock" and experimental_mixed_media_enabled and asset_strategy is not None:
                    meta = asset_strategy.get(int(scene.idx), {})
                    scene_intent = str(meta.get("intent") or "")
                    scene_asset_type = str(meta.get("asset_type") or "stock_video")
                    print(f"[ASSET] scene={scene.idx} intent={scene_intent} asset_type={scene_asset_type}")

                    if scene_asset_type in {"info_card", "dashboard_mockup", "cta_card"}:
                        try:
                            if scene_asset_type == "info_card":
                                helper = "_render_info_card"
                                path, render_meta = _render_info_card(scene, run_id=run_id)
                            elif scene_asset_type == "dashboard_mockup":
                                helper = "_render_dashboard_mockup"
                                path, render_meta = _render_dashboard_mockup(scene, run_id=run_id)
                            else:
                                helper = "_render_cta_card"
                                path, render_meta = _render_cta_card(scene, run_id=run_id)

                            scene.clip_path = str(path)
                            motion_applied = bool(
                                float(render_meta.get("zoom_end", 1.0)) > float(render_meta.get("zoom_start", 1.0))
                                or int(render_meta.get("pan_px", 0) or 0) != 0
                            )
                            print(f"[ASSET] scene={scene.idx} asset_type={scene_asset_type} helper={helper}")
                            print(
                                "[MOTION] "
                                f"scene={scene.idx} asset_type={scene_asset_type} "
                                f"duration={float(render_meta.get('duration', duration)):.2f} "
                                f"zoom_start={float(render_meta.get('zoom_start', 1.0)):.2f} "
                                f"zoom_end={float(render_meta.get('zoom_end', 1.0)):.2f} "
                                f"pan_px={int(render_meta.get('pan_px', 0) or 0)} "
                                f"motion_applied={motion_applied} "
                                f"ffmpeg_success={bool(render_meta.get('ffmpeg_success'))} "
                                f"fallback_used={bool(render_meta.get('fallback_used'))}"
                            )
                            return
                        except Exception as e:
                            print(f"[ASSET] Render failed for scene {scene.idx} asset_type={scene_asset_type}: {e} (falling back to stock_video)")
                            traceback.print_exc()
                            scene_asset_type = "stock_video"
                # --- Stock footage fallback (Batch 2A: improved query logic) ---
                if scene.clip_url:
                    try:
                        await _download_file(scene.clip_url, stock_out_path, client=client)
                        if await _is_valid_video(stock_out_path, scene_part=scene.part):
                            scene.clip_path = str(stock_out_path)
                            if mode == "stock":
                                print(f"[ASSET] scene={scene.idx} asset_type=stock_video source=clip_url")
                            return
                        else:
                            print(f"[FETCH] Invalid/corrupt video from clip_url for scene {scene.idx}, retrying search...")
                    except Exception as e:
                        print(f"[FETCH] Download failed for clip_url scene {scene.idx}: {e}")
                        traceback.print_exc()
                
                # Batch 2A: Try query candidates sequentially with scoring
                candidates = _scene_query_candidates(scene)
                # Strict hook fallback order (approved): add strong hook queries + safe hook query,
                # and if still no match -> fail hook (no reuse).
                if scene.part == "hook":
                    extended = list(candidates)
                    for q in _hook_fallback_queries():
                        if q not in extended:
                            extended.append(q)
                    safe_q = "person surprised reaction close up"
                    if safe_q not in extended:
                        extended.append(safe_q)
                    candidates = extended[:8]
                rejected_clips = []
                winning_query = ""
                matched_concepts = _match_concept_families(scene)
                
                for query in candidates:
                    url_pexels = await _search_pexels_video(query, duration, client=client)
                    url_pixabay = await _search_pixabay_video(query, duration, client=client)

                    # Try both sources deterministically per query. This avoids a common failure mode where
                    # Pexels returns a duplicate/low-score clip and we never consider the Pixabay alternative.
                    for source, url in (("pexels", url_pexels), ("pixabay", url_pixabay)):
                        if not url:
                            continue
                        try:
                            # Extract clip title from URL for logging
                            clip_title = url.split("/")[-1][:80] if "/" in url else "unknown"

                            # Score this clip (Batch 2A)
                            score, rejection = _score_clip_quality_for_scene(
                                clip_title,
                                clip_source=source,
                                scene_part=scene.part,
                                query=query,
                                role_label=str(getattr(scene, "role_label", "") or ""),
                                used_clips=used_clips,
                                recent_visual_profiles=list(recent_visual_profiles),
                                matched_concepts=matched_concepts,
                            )

                            if rejection:
                                rejected_clips.append((clip_title, rejection))
                                continue

                            # Clip accepted - try to download
                            await _download_file(url, stock_out_path, client=client)
                            if await _is_valid_video(stock_out_path, scene_part=scene.part):
                                clip_id = f"{source}:{clip_title}"
                                used_clips.add(clip_id)
                                winning_profile = _build_visual_profile(
                                    scene=scene,
                                    query=query,
                                    clip_title=clip_title,
                                    clip_source=source,
                                    matched_concepts=matched_concepts,
                                )
                                recent_visual_profiles.insert(0, winning_profile)
                                recent_visual_profiles[:] = recent_visual_profiles[:2]
                                winning_query = query
                                scene.clip_path = str(stock_out_path)
                                print(
                                    f"[VISUAL_FAMILY] scene={scene.idx} "
                                    f"archetype={winning_profile.get('archetype')} "
                                    f"environment_family={winning_profile.get('environment_family')} "
                                    f"winning_query=\"{winning_query}\""
                                )

                                if mode == "stock":
                                    if experimental_mixed_media_enabled and asset_strategy is not None:
                                        intent_label = scene_intent or asset_strategy.get(int(scene.idx), {}).get("intent", "")
                                        print(
                                            f"[ASSET] scene={scene.idx} intent={intent_label} "
                                            f"asset_type=stock_video winning_query='{winning_query}'"
                                        )
                                    else:
                                        print(
                                            f"[ASSET] scene={scene.idx} "
                                            f"asset_type=stock_video winning_query='{winning_query}'"
                                        )

                                _log_scene_query_process(
                                    scene_idx=scene.idx,
                                    scene_part=scene.part,
                                    candidates=candidates,
                                    winning_query=winning_query,
                                    winning_clip_source=source,
                                    winning_clip_title=clip_title,
                                    winning_profile=winning_profile,
                                    rejected_clips=rejected_clips,
                                )
                                return
                            else:
                                print(
                                    f"[FETCH] Invalid/corrupt video from {source} query '{query}' "
                                    f"for scene {scene.idx}, trying next..."
                                )
                        except Exception as e:
                            print(f"[FETCH] Download failed for {source} query '{query}' scene {scene.idx}: {e}")
                            traceback.print_exc()
                
                print(f"[FETCH] No valid video found for scene {scene.idx}")

        try:
            await asyncio.gather(*[_fetch_one(scene) for scene in scenes])
        except Exception as e:
            print(f"[FETCH] Exception during scene clip fetching: {e}")
            traceback.print_exc()
            raise

    missing = [scene for scene in scenes if not scene.clip_path]
    if missing:
        missing_details = []
        for scene in missing:
            candidate_queries = _scene_query_candidates(scene)
            missing_details.append(
                " | ".join([
                    f"scene={scene.idx}",
                    f"part={scene.part}",
                    f"subtitle={repr((scene.subtitle or '')[:120])}",
                    f"visual={repr((scene.visual_description or '')[:160])}",
                    f"queries={candidate_queries}",
                ])
            )
        detail_text = "; ".join(missing_details)
        print(f"[FETCH] Explicit stock search failure: {detail_text}")
        if len(missing) == len(scenes):
            raise RuntimeError("No matching stock clips found for any scene. Try broader wording or stronger visuals.")
        raise RuntimeError("Failed to find relevant stock clip(s): " + ", ".join(str(scene.idx) for scene in missing))

    return scenes


def _fit_vertical(clip: VideoFileClip, target_w: int = FAST_TARGET_W, target_h: int = FAST_TARGET_H) -> VideoFileClip:
    scale = max(target_w / clip.w, target_h / clip.h)
    resized = clip.resize(scale)
    x1 = (resized.w - target_w) / 2
    y1 = (resized.h - target_h) / 2
    return resized.crop(x1=x1, y1=y1, x2=x1 + target_w, y2=y1 + target_h)


def _srt_timestamp(sec: float) -> str:
    sec = max(0, float(sec))
    h = int(sec // 3600)
    sec %= 3600
    m = int(sec // 60)
    sec %= 60
    s = int(sec)
    ms = int(round((sec - s) * 1000))
    return f"{h:02}:{m:02}:{s:02},{ms:03}"


def _write_ass(scenes: List[ScenePlan], path: Path, audio_path: Optional[str] = None,
               caption_style: Optional[str] = None, timing_info: Optional[dict] = None):
    """Generate MrBeast/TikTok-style ASS captions from scene list."""
    try:
        from utils.caption_generator import generate_ass_from_scenes, _ASS_STYLE  # type: ignore
    except Exception:
        # When invoked from repo root (e.g. scripts/tests), the module path is backend.utils.*
        from backend.utils.caption_generator import generate_ass_from_scenes, _ASS_STYLE  # type: ignore
    content = generate_ass_from_scenes(
        scenes, audio_path=audio_path, caption_style=caption_style, timing_info=timing_info
    )

    dialogue_count = content.count("Dialogue:")
    if dialogue_count <= 0:
        allow_placeholder = os.getenv("ALLOW_RENDER_WITHOUT_CAPTIONS", "0") == "1"
        if not allow_placeholder:
            raise RuntimeError("Caption generation produced 0 Dialogue lines (refusing to render without captions).")
        print(f"[CAPTION] WARNING: No captions generated for {len(scenes)} scenes (writing placeholder).")
        content = f"""[Script Info]
Title: Threadforge Dynamic Captions
ScriptType: v4.00+
WrapStyle: 0
ScaledBorderAndShadow: yes
PlayResX: 720
PlayResY: 1280

[V4+ Styles]
Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding
{_ASS_STYLE}

[Events]
Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text
Dialogue: 0,0:00:00.00,0:00:05.00,Default,,0,0,0,,CAPTIONS UNAVAILABLE
"""

    path.write_text(content, encoding="utf-8")
    print(f"[CAPTION] Generated ASS file with {dialogue_count} caption lines")


def _mean_luma_from_frame(frame) -> float:
    try:
        from PIL import Image, ImageStat
        return float(ImageStat.Stat(Image.fromarray(frame).convert("L")).mean[0])
    except Exception:
        return 255.0


def _sample_video_luma(path: Path, sample_points: Optional[list[float]] = None) -> float:
    points = sample_points or [0.15, 0.35, 0.55]
    try:
        clip = VideoFileClip(str(path))
        duration = max(0.2, float(clip.duration or 0.2))
        values: list[float] = []
        for p in points:
            t = min(max(0.0, duration * float(p)), max(0.0, duration - 0.05))
            values.append(_mean_luma_from_frame(clip.get_frame(t)))
        clip.close()
        return float(sum(values) / max(1, len(values)))
    except Exception:
        return 255.0


def _enhance_dark_image(img):
    from PIL import ImageEnhance
    boosted = ImageEnhance.Brightness(img).enhance(1.45)
    return ImageEnhance.Contrast(boosted).enhance(1.25)


def _generate_hf_thumbnail_background(title_text: str, width: int, height: int):
    hf_token = (os.getenv("HF_TOKEN") or "").strip()
    if not hf_token:
        return None

    model = os.getenv("HF_THUMBNAIL_MODEL", os.getenv("HF_IMAGE_MODEL", "black-forest-labs/FLUX.1-schnell"))
    api_url = f"https://router.huggingface.co/hf-inference/models/{model}"
    prompt = (
        "Cinematic vertical social media thumbnail background, bright and high contrast, "
        "clean composition, focal subject area, no logos, no watermark, no readable text. "
        f"Topic: {(title_text or '').strip()}"
    )
    payload = {
        "inputs": prompt,
        "parameters": {
            "width": int(width),
            "height": int(height),
            "num_inference_steps": 4,
            "guidance_scale": 0.0,
        },
    }
    headers = {
        "Authorization": f"Bearer {hf_token}",
        "Content-Type": "application/json",
        "Accept": "image/png",
    }
    try:
        with httpx.Client(timeout=45.0) as client:
            resp = client.post(api_url, headers=headers, json=payload)
        if resp.status_code == 200:
            from io import BytesIO
            from PIL import Image
            return Image.open(BytesIO(resp.content)).convert("RGB")
        print(f"[THUMBNAIL] HF background unavailable (HTTP {resp.status_code})")
        return None
    except Exception as exc:
        print(f"[THUMBNAIL] HF background generation failed: {exc}")
        return None


def _subtitle_filter(caption_path: Path) -> str:
    """Return ffmpeg -vf filter string. Supports both .ass and .srt."""
    cap_str = str(caption_path).replace('\\', '/')
    cap_str = cap_str.replace("'", "\\'")
    # Windows drive letters include ":" which ffmpeg parses as an option separator in filters.
    # Escape it so paths like C:/... work reliably.
    if re.match(r"^[A-Za-z]:/", cap_str):
        cap_str = cap_str.replace(":", "\\:")
    if str(caption_path).lower().endswith(".ass"):
        return f"ass='{cap_str}'"
    return (
        "subtitles='" + cap_str + "'"
        ":force_style='FontName=Arial,Bold=-1,FontSize=24,PrimaryColour=&H00FFFFFF,"
        "OutlineColour=&H00000000,BorderStyle=1,Outline=5,Shadow=1,Alignment=2,MarginV=60'"
    )


def render_thumbnail(video_path: str, title_text: str, output_path: str = None) -> str:
    """Overlay bold title text on a thumbnail frame in PORTRAIT aspect ratio 1080×1920.
    Uses Pillow only — zero API credits consumed.
    Reuses the existing raw thumbnail JPG if it already exists,
    otherwise extracts a fresh frame from the video.
    """
    from PIL import Image, ImageDraw, ImageFont

    if not output_path:
        output_path = str(video_path).replace(".mp4", ".jpg")

    # Prefer loading the existing raw thumbnail (faster than re-reading video)
    img = None
    if os.path.exists(output_path):
        try:
            img = Image.open(output_path).convert("RGB")
        except Exception:
            img = None

    if img is None:
        try:
            from moviepy.editor import VideoFileClip as _VFC
            clip = _VFC(str(video_path))
            # Prefer a later frame to avoid intro overlays/captions being captured mid-word.
            t = min(max(0.0, clip.duration * 0.35), max(0.0, clip.duration - 0.1))
            frame = clip.get_frame(t)
            clip.close()
            img = Image.fromarray(frame)
        except Exception as e:
            print(f"[THUMBNAIL] Frame extract failed, using black bg: {e}")
            img = Image.new("RGB", (1080, 1920), (0, 0, 0))
    
    # CRITICAL: Ensure thumbnail is always portrait 1080×1920 for vertical shorts
    w, h = img.size
    if w > h:  # Landscape detected, rotate or resize to portrait
        # Resize to portrait, maintaining width priority (1080 is standard short width)
        img = img.resize((1080, 1920), Image.Resampling.LANCZOS)
    elif (w, h) != (1080, 1920):  # Not exactly portrait 1080×1920, normalize
        img = img.resize((1080, 1920), Image.Resampling.LANCZOS)

    # If frame is too dark, try HF-generated thumbnail background; fallback to local enhancement.
    from PIL import ImageStat
    min_luma = _env_float("THUMBNAIL_MIN_LUMA", "24")
    luma = float(ImageStat.Stat(img.convert("L")).mean[0])
    if luma < min_luma:
        # Gate 5: dry-run makes ZERO hidden probes — the HuggingFace
        # inference call for a dark-frame background is skipped when
        # the VIDEO_GENERATION_DRY_RUN brake is on; the local
        # enhancement below is used instead.
        hf_bg = None
        if os.getenv("VIDEO_GENERATION_DRY_RUN", "1") != "1":
            hf_bg = _generate_hf_thumbnail_background(title_text=title_text, width=1080, height=1920)
        if hf_bg is not None:
            img = hf_bg.resize((1080, 1920), Image.Resampling.LANCZOS)
            luma = float(ImageStat.Stat(img.convert("L")).mean[0])
            print(f"[THUMBNAIL] Replaced dark frame with HF background (luma={luma:.1f})")
        else:
            img = _enhance_dark_image(img)
            luma = float(ImageStat.Stat(img.convert("L")).mean[0])
            print(f"[THUMBNAIL] Enhanced dark frame locally (luma={luma:.1f})")

    width, height = img.size
    title_text = (title_text or "").upper().strip()
    if not title_text:
        img.save(output_path, "JPEG", quality=90)
        return output_path

    # Font selection — Impact > Arial Black > Arial Bold (Windows),
    # then Linux bold faces (the VM has no Windows fonts; without
    # these the overlay fell back to Pillow's tiny default bitmap
    # font and the thumbnail text was unreadable — issue #145).
    font_size = max(44, width // 10)
    font = None
    for fp in [
        "C:/Windows/Fonts/impact.ttf",
        "C:/Windows/Fonts/ariblk.ttf",
        "C:/Windows/Fonts/arialbd.ttf",
        "C:/Windows/Fonts/verdanab.ttf",
        "/usr/share/fonts/truetype/noto/NotoSans-ExtraBold.ttf",
        "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    ]:
        if os.path.exists(fp):
            try:
                font = ImageFont.truetype(fp, font_size)
                break
            except Exception:
                pass
    if font is None:
        try:
            font = ImageFont.load_default()
        except Exception:
            pass

    # Word-wrap to 88% of image width
    draw_tmp = ImageDraw.Draw(img)
    max_text_w = int(width * 0.88)
    words = title_text.split()
    lines: list = []
    current = ""
    for word in words:
        test = f"{current} {word}".strip()
        try:
            bbox = draw_tmp.textbbox((0, 0), test, font=font)
            tw = bbox[2] - bbox[0]
        except Exception:
            tw = len(test) * (font_size // 2)
        if tw <= max_text_w:
            current = test
        else:
            if current:
                lines.append(current)
            current = word
    if current:
        lines.append(current)
    lines = lines[:3]

    line_height = int(font_size * 1.28)
    total_h = len(lines) * line_height
    # Keep more safe area from the bottom so platform UI does not clip headline text.
    y_start = height - total_h - int(height * 0.14)

    # Dark gradient overlay on lower area for text legibility
    overlay_top = max(0, y_start - int(font_size * 0.6))
    overlay_h = height - overlay_top
    overlay = Image.new("RGBA", (width, overlay_h), (0, 0, 0, 0))
    ov_draw = ImageDraw.Draw(overlay)
    for row in range(overlay_h):
        alpha = int(200 * (row / max(1, overlay_h)))
        ov_draw.line([(0, row), (width - 1, row)], fill=(0, 0, 0, alpha))
    img_rgba = img.convert("RGBA")
    img_rgba.paste(overlay, (0, overlay_top), overlay)
    img = img_rgba.convert("RGB")
    draw = ImageDraw.Draw(img)

    # Draw text with thick black stroke then white fill
    stroke_w = max(3, font_size // 12)
    for i, line in enumerate(lines):
        y = y_start + i * line_height
        try:
            bbox = draw.textbbox((0, 0), line, font=font)
            tw = bbox[2] - bbox[0]
        except Exception:
            tw = len(line) * (font_size // 2)
        x = (width - tw) // 2
        draw.text(
            (x, y),
            line,
            font=font,
            fill=(255, 255, 255),
            stroke_width=stroke_w,
            stroke_fill=(0, 0, 0),
        )

    img.save(output_path, "JPEG", quality=92)
    print(f"[THUMBNAIL] Styled thumbnail saved: {output_path}")
    return output_path


from moviepy.editor import AudioFileClip

def _ffprobe_duration(path: str) -> float:
    """Fast duration probe via ffprobe. Returns 0.0 when unreadable."""
    import subprocess
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, text=True, timeout=15,
        )
        return max(0.0, float(out.stdout.strip()))
    except Exception:
        return 0.0


def _timed_assemble(fn):
    """Record one 'assemble' stage row when the caller passes job_id.

    Phase 4, Gate 2: the shot-plan worker passes ``job_id`` +
    ``stage_db_path`` so the assembly time lands in
    ``render_stage_timings`` as the ``assemble`` stage. Callers that
    do not pass ``job_id`` (the batch worker, one-off scripts)
    record nothing — no behaviour change. Recording never raises
    (see ``utils.render_stages``). When the ffmpeg path fails and
    the dispatcher falls back to moviepy, each attempt writes its
    own row — the bench harness sums durations per stage, so the
    total assembly time is still the sum of the attempts.
    """
    import functools

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        job_id = kwargs.get("job_id")
        if job_id is None:
            return fn(*args, **kwargs)
        from utils.render_stages import record_stage_timing

        started = _time_mod.perf_counter()
        failure = None
        try:
            return fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 — recorded, then re-raised
            failure = f"FAILED: {type(exc).__name__}: {exc}"[:200]
            raise
        finally:
            record_stage_timing(
                kwargs.get("stage_db_path"),
                job_id=job_id,
                stage="assemble",
                started_at=started,
                detail=failure,
            )

    return wrapper


@contextlib.contextmanager
def _child_stage(job_id, db_path, stage, detail=None):
    """Record an ``assemble.*`` child stage row (only when job_id is set).

    Yields a dict; set ``holder["detail"]`` inside the block to
    refine the detail. Children sit INSIDE the ``assemble`` total row
    (readers must not sum them with it). Never raises from recording
    and never alters the wrapped block's outcome.
    """
    holder = {"detail": detail}
    started = _time_mod.perf_counter()
    failure = None
    try:
        yield holder
    except Exception as exc:  # noqa: BLE001 — recorded, then re-raised
        failure = f"FAILED: {type(exc).__name__}: {exc}"[:200]
        raise
    finally:
        if job_id is not None:
            try:
                from utils.render_stages import record_stage_timing

                note = holder.get("detail")
                if failure:
                    note = failure + (f" | {note}" if note else "")
                record_stage_timing(
                    db_path,
                    job_id=job_id,
                    stage=stage,
                    started_at=started,
                    detail=note,
                )
            except Exception:  # noqa: BLE001 — instrumentation only
                pass


@_timed_assemble
def assemble_video_ffmpeg(scenes: List[ScenePlan], run_id: str, fps: int = 30, audio_path: str = None, *, job_id: str | None = None, stage_db_path=None, caption_style: str | None = None) -> Dict[str, str]:
    """
    ffmpeg-native assembly — no moviepy.

    Per scene: trim (or stream-loop) to the scene duration, cover-scale to
    1080x1920 + center crop, then concat, burn ASS captions, mux audio, and
    encode libx264 in a single ffmpeg pass. Typically 5-20x faster than the
    moviepy path and uses a fraction of the RAM.
    """
    import subprocess

    ass_path = TEMP_DIR / f"{run_id}.ass"
    final_path = ASSETS_DIR / f"{run_id}.mp4"
    render_fps = max(24, min(60, int(fps or 30)))

    valid: list[tuple[str, float]] = []
    for scene in scenes:
        scene_duration = max(1.2, float(scene.end - scene.start))
        src = scene.clip_path
        if not src or not Path(src).exists():
            print(f"[VIDEO] ffmpeg path skipping scene {scene.idx}: missing clip")
            continue
        src_dur = _ffprobe_duration(str(src))
        if src_dur <= 0:
            print(f"[VIDEO] ffmpeg path skipping scene {scene.idx}: unreadable clip")
            continue
        valid.append((str(src), scene_duration))

    if not valid:
        raise RuntimeError("Failed to assemble video: no valid source clips.")

    caption_info: dict = {}
    with _child_stage(job_id, stage_db_path, "assemble.captions") as _st:
        _write_ass(scenes, ass_path, audio_path=audio_path, caption_style=caption_style, timing_info=caption_info)
        _st["detail"] = f"timing_source={caption_info.get('timing_source')}"

    cmd: list[str] = ["ffmpeg", "-y"]
    filter_parts: list[str] = []
    for i, (src, dur) in enumerate(valid):
        src_dur = _ffprobe_duration(src)
        if src_dur < dur - 0.05:
            cmd += ["-stream_loop", "-1"]  # loop short clips instead of freezing
        cmd += ["-t", f"{dur:.3f}", "-i", src]
        # cover-scale to 1080x1920 + center crop == _fit_vertical()
        filter_parts.append(
            f"[{i}:v]setpts=PTS-STARTPTS,"
            f"scale=1080:1920:force_original_aspect_ratio=increase,"
            f"crop=1080:1920,fps={render_fps},format=yuv420p[v{i}]"
        )
    concat_inputs = "".join(f"[v{i}]" for i in range(len(valid)))
    filter_parts.append(f"{concat_inputs}concat=n={len(valid)}:v=1:a=0[vcat]")
    filter_parts.append(f"[vcat]{_subtitle_filter(ass_path)}[vout]")
    # All -i inputs must precede output options (-filter_complex/-map), so the
    # audio input goes right after the scene clips.
    has_audio = bool(audio_path and Path(audio_path).exists())
    if has_audio:
        cmd += ["-i", str(audio_path)]
    cmd += ["-filter_complex", ";".join(filter_parts), "-map", "[vout]"]
    if has_audio:
        cmd += ["-map", f"{len(valid)}:a",
                "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-shortest"]
    crf = os.getenv("VIDEO_FFMPEG_CRF", "21")
    # Phase 3, Gate 4: encoder via get_encoder() (NVENC where usable,
    # libx264 otherwise). Quality stays the VIDEO_FFMPEG_CRF value
    # (CRF for libx264, CQ for NVENC) — this gate changes the codec
    # selection, not the output quality.
    codec, encoder_args = get_encoder(quality=crf)
    cmd += ["-c:v", codec, *encoder_args, "-movflags", "+faststart",
            "-threads", str(max(2, os.cpu_count() or 4)),
            str(final_path)]

    print(f"[VIDEO] ffmpeg fast-path ({codec}): {len(valid)} scenes -> {final_path}")
    try:
        # One ffmpeg pass does scale/crop/concat/caption-burn/audio-mux/
        # encode, so the audio mix cannot be timed separately.
        with _child_stage(
            job_id, stage_db_path, "assemble.stitch_encode",
            f"codec={codec} scenes={len(valid)} audio_mux=inside",
        ):
            subprocess.run(cmd, check=True, timeout=900,
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                           text=True, errors="replace")
    except subprocess.CalledProcessError as exc:
        stderr_tail = "\n".join((exc.stderr or "").strip().splitlines()[-20:])
        detail = f"{exc}\nffmpeg stderr (last 20 lines):\n{stderr_tail}"
        allow_no_captions = os.getenv("ALLOW_RENDER_WITHOUT_CAPTIONS", "0") == "1"
        if not allow_no_captions:
            raise RuntimeError(f"ffmpeg assembly failed (refusing to render without captions): {detail}") from exc
        raise RuntimeError(f"ffmpeg assembly failed: {detail}") from exc

    # Portrait thumbnail from the first source clip (no burned-caption artifacts)
    thumbnail_path = str(final_path).replace(".mp4", ".jpg")
    try:
        first_src = valid[0][0]
        t = min(max(0.0, _ffprobe_duration(first_src) * 0.35),
                max(0.0, _ffprobe_duration(first_src) - 0.1))
        with _child_stage(job_id, stage_db_path, "assemble.thumbnail"):
            subprocess.run(
                ["ffmpeg", "-y", "-ss", f"{t:.2f}", "-i", first_src,
                 "-frames:v", "1", "-s", "1080x1920", "-q:v", "3", thumbnail_path],
                check=True, timeout=60,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        print(f"[THUMBNAIL] Saved portrait thumbnail (1080x1920): {thumbnail_path}")
    except Exception as e:
        print(f"[THUMBNAIL] Failed to generate thumbnail: {e}")
        thumbnail_path = None

    return {
        "video_path": str(final_path),
        "subtitle_path": str(ass_path),
        "caption_style": caption_info.get("caption_style"),
        "caption_words": caption_info.get("words") or [],
        "caption_timing_source": caption_info.get("timing_source"),
        "thumbnail_path": thumbnail_path,
        "ffmpeg_error": None,
        "assembler": "ffmpeg",
    }


def assemble_video(scenes: List[ScenePlan], run_id: str, fps: int = 30, audio_path: str = None, *, job_id: str | None = None, stage_db_path=None, caption_style: str | None = None) -> Dict[str, str]:
    """
    Dispatcher: ffmpeg-native fast path by default (5-20x faster, far less RAM).
    Falls back to the moviepy path on failure, or when VIDEO_ASSEMBLER=moviepy.
    Phase 4, Gate 2: ``job_id`` / ``stage_db_path`` are passed through to
    the assembler that does the work, which records the 'assemble' stage
    row (see ``_timed_assemble``) — the dispatcher itself records nothing,
    so one assembly writes exactly one row per attempt.
    """
    if os.getenv("VIDEO_ASSEMBLER", "ffmpeg").lower() == "ffmpeg":
        try:
            return assemble_video_ffmpeg(scenes, run_id, fps=fps, audio_path=audio_path, job_id=job_id, stage_db_path=stage_db_path, caption_style=caption_style)
        except Exception as e:
            print(f"[VIDEO] ffmpeg fast-path failed ({e}); falling back to moviepy")
    return _assemble_video_moviepy(scenes, run_id, fps=fps, audio_path=audio_path, job_id=job_id, stage_db_path=stage_db_path, caption_style=caption_style)


@_timed_assemble
def _assemble_video_moviepy(scenes: List[ScenePlan], run_id: str, fps: int = 30, audio_path: str = None, *, job_id: str | None = None, stage_db_path=None, caption_style: str | None = None) -> Dict[str, str]:
    ass_path = TEMP_DIR / f"{run_id}.ass"
    final_path = ASSETS_DIR / f"{run_id}.mp4"


    # --- Robust error handling for video clips ---
    clips = []
    invalid_clips = []
    print("[VIDEO] Scene clip paths:")

    import traceback
    for scene in scenes:
        scene_duration = max(1.2, float(scene.end - scene.start))
        src = scene.clip_path
        print(f"  Scene {scene.idx}: {src}")
        if not src or not Path(src).exists():
            invalid_clips.append((scene.idx, src))
            continue

        try:
            clip = VideoFileClip(src)
            # Validate video: check duration and try to get a frame
            if not hasattr(clip, 'duration') or clip.duration is None or clip.duration <= 0:
                print(f"[VIDEO] Invalid video (no duration) for scene {scene.idx}: {src}")
                invalid_clips.append((scene.idx, src))
                continue
            try:
                _ = clip.get_frame(0)
            except Exception as frame_exc:
                print(f"[VIDEO] Invalid/corrupt video (cannot read frame) for scene {scene.idx}: {src} ({frame_exc})")
                traceback.print_exc()
                invalid_clips.append((scene.idx, src))
                continue
        except Exception as e:
            print(f"[VIDEO] Failed to load video for scene {scene.idx}: {src} ({e})")
            traceback.print_exc()
            invalid_clips.append((scene.idx, src))
            continue

        available_headroom = max(0.0, clip.duration - scene_duration)
        start_offset = 0.0
        if available_headroom > 0.2:
            pattern_seed = (scene.idx * 0.87) + (scene.start * 0.13)
            start_offset = min(available_headroom, pattern_seed % available_headroom)

        if clip.duration < scene_duration:
            # Use MoviePy loop effect to avoid reusing/closing the same clip object,
            # which can invalidate reader state during final render.
            clip = clip.fx(vfx.loop, duration=scene_duration)
        else:
            clip = clip.subclip(start_offset, start_offset + scene_duration)

        clip = _fit_vertical(clip)
        # Normalize scene exposure to keep visual tone consistent across stitched stock clips.
        try:
            luma = _mean_luma_from_frame(clip.get_frame(min(max(0.0, clip.duration * 0.35), max(0.0, clip.duration - 0.05))))
            if luma < 55:
                clip = clip.fx(vfx.colorx, 1.32)
            elif luma < 75:
                clip = clip.fx(vfx.colorx, 1.18)
            elif luma > 190:
                clip = clip.fx(vfx.colorx, 0.92)
        except Exception:
            pass
        is_rendered_card = False
        try:
            name = Path(src).name.lower()
            is_rendered_card = any(tag in name for tag in ["_info.mp4", "_dash.mp4", "_cta.mp4"])
        except Exception:
            is_rendered_card = False

        if not FAST_DISABLE_EFFECTS and (scene.idx % 2 == 0) and not is_rendered_card:
            clip = clip.fx(vfx.resize, lambda t: 1 + 0.02 * (t / max(0.01, clip.duration)))
        if not FAST_DISABLE_EFFECTS:
            fade_d = min(0.12, max(0.0, clip.duration * 0.25))
            if fade_d > 0.01:
                clip = clip.fadein(fade_d).fadeout(fade_d)
        clips.append(clip)

    if invalid_clips:
        print(f"[VIDEO] Invalid or missing video clips: {invalid_clips}")
    if not clips:
        raise RuntimeError(f"Failed to assemble video: no valid source clips. Invalid clips: {invalid_clips}")

    caption_info: dict = {}
    with _child_stage(job_id, stage_db_path, "assemble.captions") as _st:
        _write_ass(scenes, ass_path, audio_path=audio_path, caption_style=caption_style, timing_info=caption_info)
        _st["detail"] = f"timing_source={caption_info.get('timing_source')}"

    # Use stronger encoding profile when dark scenes dominate to reduce muddy compression.
    dark_scene_count = 0
    sampled = 0
    dark_cutoff = _env_float("VIDEO_DARK_SCENE_LUMA", "28")
    for scene in scenes[:4]:
        src = getattr(scene, "clip_path", None)
        if src and Path(src).exists():
            sampled += 1
            if _sample_video_luma(Path(src), sample_points=[0.2, 0.45]) < dark_cutoff:
                dark_scene_count += 1

    dark_ratio = (dark_scene_count / sampled) if sampled else 0.0
    tutorial_terms = {"learn", "learning", "beginner", "guide", "tutorial", "master", "day", "days", "prompt", "course"}
    script_tokens = _semantic_tokens(" ".join([(getattr(s, "source_text", "") or "") for s in scenes]))
    tutorial_mode = bool(script_tokens.intersection(tutorial_terms))
    chosen_crf = "19" if tutorial_mode else ("20" if dark_ratio >= 0.4 else "22")
    chosen_bitrate = "3200k" if tutorial_mode else ("2600k" if dark_ratio >= 0.4 else "2200k")
    print(f"[VIDEO] Quality profile dark_ratio={dark_ratio:.2f}, crf={chosen_crf}, bitrate={chosen_bitrate}")

    render_fps = max(24, min(60, int(fps or 30)))
    final = concatenate_videoclips(clips, method="compose").set_fps(render_fps)
    ffmpeg_error = None
    audio_clip = None
    temp_audiofile = None
    # Add audio if provided
    if audio_path and Path(audio_path).exists():
        try:
            size = Path(audio_path).stat().st_size
            print(f"[AUDIO] Merging audio: {audio_path} ({size} bytes)")
            audio_clip = AudioFileClip(audio_path)
            final = final.set_audio(audio_clip)
            temp_audiofile = str((TEMP_DIR / f"{run_id}_audio.m4a").resolve())
        except Exception as e:
            ffmpeg_error = f"Audio merge failed: {e}"
            print(f"[AUDIO] Audio merge failed: {e}")
    with _child_stage(job_id, stage_db_path, "assemble.stitch_encode", "assembler=moviepy"):
        try:
            final.write_videofile(
                str(final_path),
                codec="libx264",
                bitrate=chosen_bitrate,
                audio=True if audio_path and Path(audio_path).exists() else False,
                audio_codec="aac",
                audio_bitrate="192k",
                audio_fps=44100,
                temp_audiofile=temp_audiofile,
                remove_temp=True,
                fps=render_fps,
                threads=max(2, os.cpu_count() or 4),
                ffmpeg_params=[
                    "-preset", "veryfast",
                    "-crf", chosen_crf,
                    "-pix_fmt", "yuv420p",
                    "-movflags", "+faststart",
                    "-vf", _subtitle_filter(ass_path),
                ],
                logger=None,
            )
        except Exception as exc:
            ffmpeg_error = str(exc)
            allow_no_captions = os.getenv("ALLOW_RENDER_WITHOUT_CAPTIONS", "0") == "1"
            if not allow_no_captions:
                raise RuntimeError(f"Subtitle burn failed (refusing to render without captions): {ffmpeg_error}")
            final.write_videofile(
                str(final_path),
                codec="libx264",
                bitrate=chosen_bitrate,
                audio=True if audio_path and Path(audio_path).exists() else False,
                audio_codec="aac",
                audio_bitrate="192k",
                audio_fps=44100,
                temp_audiofile=temp_audiofile,
                remove_temp=True,
                fps=render_fps,
                threads=max(2, os.cpu_count() or 4),
                ffmpeg_params=[
                    "-preset", "veryfast",
                    "-crf", chosen_crf,
                    "-pix_fmt", "yuv420p",
                    "-movflags", "+faststart",
                ],
                logger=None,
            )
    # --- Generate thumbnail from first source clip when possible (avoid burned caption artifacts) ---
    thumbnail_path = str(final_path).replace('.mp4', '.jpg')
    try:
        thumb_source = str(final_path)
        first_clip_path = next((s.clip_path for s in scenes if getattr(s, "clip_path", None) and Path(s.clip_path).exists()), None)
        if first_clip_path:
            thumb_source = str(first_clip_path)

        thumb_clip = VideoFileClip(thumb_source)
        # Use a later frame to reduce chance of transitional overlays.
        t = min(max(0.0, thumb_clip.duration * 0.35), max(0.0, thumb_clip.duration - 0.1))
        frame = thumb_clip.get_frame(t)
        from PIL import Image
        im = Image.fromarray(frame)
        # CRITICAL: Ensure portrait aspect ratio 1080×1920 for shorts
        w, h = im.size
        if w > h:  # Landscape detected
            im = im.resize((1080, 1920), Image.Resampling.LANCZOS)
        elif (w, h) != (1080, 1920):
            im = im.resize((1080, 1920), Image.Resampling.LANCZOS)
        im.save(thumbnail_path, "JPEG", quality=92)
        thumb_clip.close()
        print(f"[THUMBNAIL] Saved portrait thumbnail (1080x1920) from {thumb_source}: {thumbnail_path}")
    except Exception as e:
        print(f"[THUMBNAIL] Failed to generate thumbnail: {e}")
        thumbnail_path = None
    finally:
        final.close()
        if audio_clip is not None:
            try:
                audio_clip.close()
            except Exception:
                pass
        for c in clips:
            c.close()

    return {
        "video_path": str(final_path),
        "subtitle_path": str(ass_path),
        "caption_style": caption_info.get("caption_style"),
        "caption_words": caption_info.get("words") or [],
        "caption_timing_source": caption_info.get("timing_source"),
        "thumbnail_path": thumbnail_path,
        "ffmpeg_error": ffmpeg_error,
    }


def make_scene_response(scenes: List[ScenePlan]) -> List[Dict]:
    rows = []
    for scene in scenes:
        rows.append({
            "scene": scene.idx,
            "start": scene.start,
            "end": scene.end,
            "part": scene.part,
            # Spoken script (caption + narration alignment). Must remain immutable after planning.
            "source_text": _clean_text(scene.source_text or scene.subtitle),
            "subtitle": _clean_text(scene.subtitle or scene.source_text),
            "visual_description": scene.visual_description,
            "keywords": scene.keywords,
            # Display-only (never used as a subtitle fallback).
            "on_screen_text": _clean_text(getattr(scene, "on_screen_text", "") or scene.subtitle),
            "energy": scene.energy,
            "clip_url": scene.clip_url,
            "use_runway": bool(scene.use_runway),
            "credits_cost": float(scene.credits_cost or 0.0),
            "reason": scene.allocation_reason,
        })
    return rows


def new_run_id() -> str:
    return f"vid_{uuid.uuid4().hex[:12]}"
