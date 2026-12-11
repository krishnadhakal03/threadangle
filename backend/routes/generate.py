import json
import asyncio
import logging
import os
import time as _time
import uuid
import io
import base64
import re
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

import httpx

from fastapi import APIRouter, Depends, HTTPException, Body, BackgroundTasks, File, Form, Header, UploadFile
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, and_, func

from database import get_db, AsyncSessionLocal
from models import User, Generation, BatchJob
from utils.batch_queue import (
    batch_is_cancelled,
    create_batch_row,
    find_batch_by_idempotency_key,
    mark_batch_processing,
    refresh_batch_progress,
)
from utils.ai import extract_content_from_url, generate_content as ai_generate, build_prompt, parse_response, generate_video_plan, client as anthropic_client
from utils.youtube import is_youtube_url, get_youtube_transcript, get_video_metadata
from utils.voice_learning import analyze_user_voice, build_voice_prompt, should_trigger_voice_learning
from utils.hook_generator import generate_all_hook_variations
from utils.site_settings import get_plan_limit
from utils.character_manager import CharacterManager
from utils.runwayml_client import RUNWAY_CREDITS_PER_SECOND, RunwayMLClient
from utils.cost import (
    elevenlabs_chars_for,
    elevenlabs_cost_usd,
    record_costs,
    runway_actual_credits,
    runway_cost_usd,
)
from utils.video_pipeline import (
    parse_script,
    parse_clip_to_clip_structure,
    scenes_from_rows,
    build_scene_plan,
    apply_stock_hook_framework_to_scene_rows,
    resolve_duration_seconds,
    fetch_scene_clips,
    assemble_video,
    make_scene_response,
    new_run_id,
    render_thumbnail,
    strip_script_labels,
)

# Import the TTS function directly
from routes.voice_gen import generate_voice, VoiceGenRequest
from utils.youtube_seo import generate_youtube_metadata
from utils.quality_evaluator import is_export_blocked, report_from_json
from auth import require_full_access_user
from utils.render_guard import (
    acquire_render_slot,
    assert_video_duration_allowed,
    release_render_slot,
    require_video_render_access,
    run_with_render_timeout,
    server_video_rendering_enabled,
)
from utils.video_artifacts import (
    delete_generation_assets,
    generated_root,
    relative_generated_path,
    safe_move_into_run_dir,
)

router = APIRouter()

logger = logging.getLogger(__name__)

# 5-minute cache for external API credit balance calls
_credits_cache: dict = {"data": None, "expires": 0.0}

# In-memory progress tracker: generation_id → {percent, message, step, updated_at}
# Populated by background tasks; cleared when generation reaches terminal state.
_task_progress: dict[int, dict] = {}


def is_video_dry_run_enabled() -> bool:
    return os.getenv("VIDEO_GENERATION_DRY_RUN", "1") == "1"


def _preview_render_reason(*, request_dry_run: bool, env_dry_run: bool, render_enabled: bool) -> str:
    if request_dry_run:
        return "Dry run only - no MP4 rendered. Disable Dry Run in Video Studio to request a real render."
    if env_dry_run:
        return "Dry run only - no MP4 rendered. VIDEO_GENERATION_DRY_RUN is enabled on the server."
    if not render_enabled:
        return "Server rendering disabled."
    return "Real free-footage render requested."


def _log_preview_render_diag(
    *,
    event: str,
    user_email: Optional[str],
    generation_id: Optional[int],
    dry_run: bool,
    env_dry_run: bool,
    effective_dry_run: bool,
    tts_provider: Optional[str],
    scene_mode: str = "stock",
    final_mp4_path: Optional[str] = None,
    failure_reason: Optional[str] = None,
) -> None:
    path_exists = None
    if final_mp4_path:
        try:
            path_exists = Path(final_mp4_path).exists()
        except Exception:
            path_exists = False
    logger.info(
        "[generate-from-preview] event=%s user_email=%s generation_id=%s dry_run_request=%s "
        "env_dry_run=%s effective_dry_run=%s server_rendering_enabled=%s "
        "free_paid_providers_enabled=%s scene_mode=%s tts_provider=%s final_mp4_exists=%s reason=%s",
        event,
        user_email,
        generation_id,
        dry_run,
        env_dry_run,
        effective_dry_run,
        server_video_rendering_enabled(),
        is_paid_free_video_provider_enabled(),
        scene_mode,
        tts_provider,
        path_exists,
        failure_reason,
    )


def is_audio_required_enabled() -> bool:
    # Safety default ON: prevent silent final videos unless explicitly disabled.
    return os.getenv("VIDEO_REQUIRE_AUDIO", "1") == "1"


def is_silent_fallback_enabled(tts_provider: Optional[str] = None) -> bool:
    provider = str(tts_provider or os.getenv("TTS_PROVIDER", "")).strip().lower()
    return provider == "silent" or os.getenv("VIDEO_ALLOW_SILENT_FALLBACK", "0").strip().lower() in {"1", "true", "yes", "on"}


def is_paid_free_video_provider_enabled() -> bool:
    return os.getenv("FREE_VIDEO_ALLOW_PAID_PROVIDERS", "0").strip().lower() in {"1", "true", "yes", "on"}


def _is_valid_audio_file(path_value: Optional[str]) -> bool:
    if not path_value:
        return False
    try:
        p = Path(path_value)
        return p.exists() and p.is_file() and p.stat().st_size >= 1000
    except Exception:
        return False


def _log_scene_text_check(scene_idx: int, subtitle: str, on_screen_text: str, visual_description: str) -> None:
    sub_preview = str(subtitle or "")[:220].replace('"', '\\"')
    on_screen_preview = str(on_screen_text or "")[:220].replace('"', '\\"')
    vis_preview = str(visual_description or "")[:260].replace('"', '\\"')
    print(
        f"[SCENE_TEXT_CHECK] scene={scene_idx} "
        f"subtitle=\"{sub_preview}\" "
        f"on_screen_text=\"{on_screen_preview}\" "
        f"visual_description=\"{vis_preview}\""
    )


def _script_quality_issue(text: str) -> Optional[str]:
    script = (text or "").strip()
    words = re.findall(r"[A-Za-z0-9']+", script)
    char_count = len(script)
    word_count = len(words)

    min_chars = int(os.getenv("VIDEO_MIN_SCRIPT_CHARS", "80"))
    min_words = int(os.getenv("VIDEO_MIN_SCRIPT_WORDS", "12"))

    if char_count >= min_chars and word_count >= min_words:
        return None

    return (
        f"Script is too short for a quality voiceover ({word_count} words, {char_count} chars). "
        f"Please provide at least {min_words} words and {min_chars} characters."
    )


def _get_audio_duration_seconds(audio_path: Optional[str]) -> Optional[float]:
    if not _is_valid_audio_file(audio_path):
        return None
    try:
        from moviepy.editor import AudioFileClip
        clip = AudioFileClip(str(audio_path))
        duration = float(clip.duration or 0.0)
        clip.close()
        return duration if duration > 0 else None
    except Exception:
        return None


def _rebalance_scene_durations(original_durations: list[float], target_total: float) -> list[float]:
    if not original_durations:
        return []
    src_total = sum(max(0.5, float(d or 0.0)) for d in original_durations)
    if src_total <= 0:
        return original_durations

    # Keep adaptation bounded to avoid extreme pacing artifacts.
    ratio = max(0.7, min(1.35, float(target_total) / src_total))
    scaled = [max(2.0, float(d) * ratio) for d in original_durations]
    drift = target_total - sum(scaled)
    scaled[-1] = max(2.0, scaled[-1] + drift)
    return scaled


def _split_script_for_scenes(script_text: str, scene_count: int, durations: list[float]) -> list[str]:
    """
    Deterministic beat-aware segmentation for stock-mode captions.

    Goals:
    - One spoken idea per scene when possible
    - Never combine hook + step/payoff transition in one subtitle
    - Cap beat length (~12–16 words), split long beats at punctuation/comma/and/dash
    - Merge tiny beats (<4 words) into the next beat (unless a step/payoff marker)
    """
    raw = (script_text or "").strip()
    if scene_count <= 0:
        return []
    if not raw:
        return [""] * scene_count

    marker_pat = re.compile(
        r"\b(?:(?:STEP\s+(?:ONE|TWO|THREE))|(?:PAYOFF\s*[1-3]))\b\s*:?\s*",
        re.IGNORECASE,
    )

    def _is_marker_beat(t: str) -> bool:
        return bool(marker_pat.match((t or "").strip()))

    def _ensure_punct(t: str) -> str:
        t = (t or "").strip()
        if not t:
            return t
        if t[-1] not in ".!?":
            return t + "."
        return t

    beats = _segment_script_into_beats(raw)

    # 4) Choose hook/body/cta beats deterministically.
    if not beats:
        return [""] * scene_count

    # Identify the first marker beat boundary to prevent hook swallowing "Step one/Payoff 1".
    first_marker_idx = None
    for idx, b in enumerate(beats):
        if _is_marker_beat(b):
            first_marker_idx = idx
            break

    hook_beats = beats[:first_marker_idx] if first_marker_idx is not None else [beats[0]]
    body_beats = beats[first_marker_idx:] if first_marker_idx is not None else beats[1:]

    # Prefer a CTA beat from the tail.
    cta_beat = ""
    cta_tokens = {"follow", "subscribe", "download", "cta"}
    for j in range(len(body_beats) - 1, -1, -1):
        lower = body_beats[j].lower()
        if any(tok in lower for tok in cta_tokens):
            cta_beat = body_beats.pop(j)
            break
    if not cta_beat and body_beats:
        cta_beat = body_beats[-1]

    # If hook has multiple beats, keep the first as hook and push the rest into body (don’t overload hook).
    hook_primary = hook_beats[0] if hook_beats else ""
    hook_extras = hook_beats[1:] if len(hook_beats) > 1 else []
    if hook_extras:
        body_beats = hook_extras + body_beats

    print(
        "[SEGMENTATION] "
        f"total_beats={len(beats)} scene_count={scene_count} "
        f"hook_beats={len(hook_beats)} body_beats={len(body_beats)} cta_beat={'1' if bool(cta_beat) else '0'}"
    )

    # 5) Allocate beats to scenes (cap per-scene density; avoid empty scenes when possible).
    if scene_count == 1:
        return [_ensure_punct(hook_primary or " ".join(beats)).strip()]

    out: list[str] = [""] * scene_count
    out[0] = hook_primary

    # Reserve last scene for CTA if we have it; otherwise it will get whatever remains.
    body_scene_slots = max(0, scene_count - 2)
    last_idx = scene_count - 1

    # Fill body scenes sequentially.
    cursor = 0
    for sidx in range(1, 1 + body_scene_slots):
        if cursor >= len(body_beats):
            break
        out[sidx] = body_beats[cursor]
        cursor += 1

    # Remaining beats go to the last scene if CTA is absent; otherwise keep CTA there.
    out[last_idx] = cta_beat or (body_beats[cursor] if cursor < len(body_beats) else "")

    # If we still have leftover beats, we MUST merge (only when caller caps scene_count below total_beats).
    leftovers = body_beats[cursor + (1 if (not cta_beat and cursor < len(body_beats)) else 0):]
    if leftovers:
        target = last_idx if not body_scene_slots else (1 + body_scene_slots - 1)
        combined = (out[target] + " " + " ".join(leftovers)).strip()
        out[target] = combined

    # Final punctuation normalization.
    return [_ensure_punct(t).strip() if t else "" for t in out]


def _segment_script_into_beats(script_text: str) -> list[str]:
    """
    Deterministic beat segmentation with guardrails:
    - Beat length cap (~12–16 words) (default 14)
    - Split long beats at punctuation/comma/and/dash
    - Merge tiny beats (<4 words) forward (unless a marker beat)
    """
    raw = (script_text or "").strip()
    if not raw:
        return []

    MAX_BEAT_WORDS = 14
    MIN_BEAT_WORDS = 4

    marker_pat = re.compile(
        r"\b(?:(?:STEP\s+(?:ONE|TWO|THREE))|(?:PAYOFF\s*[1-3]))\b\s*:?\s*",
        re.IGNORECASE,
    )

    def _word_count(t: str) -> int:
        return len([w for w in re.split(r"\s+", (t or "").strip()) if w])

    def _is_marker_beat(t: str) -> bool:
        return bool(marker_pat.match((t or "").strip()))

    def _ensure_punct(t: str) -> str:
        t = (t or "").strip()
        if not t:
            return t
        if t[-1] not in ".!?":
            return t + "."
        return t

    def _split_long_beat(t: str) -> list[str]:
        t = (t or "").strip()
        if not t:
            return []
        if _word_count(t) <= MAX_BEAT_WORDS:
            return [t]

        clauses = [c.strip() for c in re.split(r"\s*(?:,|;|—|–|-|\band\b)\s*", t, flags=re.IGNORECASE) if c.strip()]
        if len(clauses) > 1:
            out: list[str] = []
            cur = ""
            for c in clauses:
                candidate = (cur + " " + c).strip() if cur else c
                if not cur or _word_count(candidate) <= MAX_BEAT_WORDS:
                    cur = candidate
                else:
                    out.append(cur)
                    cur = c
            if cur:
                out.append(cur)
            if all(_word_count(o) <= MAX_BEAT_WORDS for o in out):
                return out

        words = [w for w in re.split(r"\s+", t) if w]
        return [" ".join(words[i:i + MAX_BEAT_WORDS]).strip() for i in range(0, len(words), MAX_BEAT_WORDS)]

    text = re.sub(r"\s+", " ", raw.replace("\r", " ").replace("\n", " ")).strip()
    markers = list(marker_pat.finditer(text))
    segments: list[str] = []
    if markers:
        pre = text[: markers[0].start()].strip()
        if pre:
            segments.append(pre)
        for i, m in enumerate(markers):
            start = m.start()
            end = markers[i + 1].start() if i + 1 < len(markers) else len(text)
            seg = text[start:end].strip()
            if seg:
                segments.append(seg)
    else:
        segments = [text]

    beats: list[str] = []
    for seg in segments:
        parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+", seg) if p.strip()]
        if not parts:
            parts = [seg.strip()]
        for p in parts:
            beats.extend(_split_long_beat(p))

    beats = [_ensure_punct(b) for b in beats if (b or "").strip()]

    merged: list[str] = []
    i = 0
    while i < len(beats):
        cur = beats[i].strip()
        if cur and (not _is_marker_beat(cur)) and _word_count(cur) < MIN_BEAT_WORDS and (i + 1) < len(beats):
            nxt = beats[i + 1].strip()
            if nxt:
                cur = _ensure_punct((cur.rstrip(".!?") + " " + nxt).strip())
                i += 1
        merged.append(cur)
        i += 1

    return [b for b in merged if b]


class EditContentRequest(BaseModel):
    platform: str
    edited_content: str


class GenerateVideoRequest(BaseModel):
    script: str = ""
    full_script: Optional[str] = None
    hook: str | None = None
    body: str | None = None
    cta: str | None = None
    duration_seconds: int = 45
    confirmed_plan: dict | None = None
    scene_mode: str = "stock"
    niche: str | None = None
    runway_model: str = "gen4.5"  # Options: gen4.5, gen4_turbo, gen3a_turbo (cheaper)
    dry_run: Optional[bool] = None   # overrides VIDEO_GENERATION_DRY_RUN env when provided
    max_scenes: Optional[int] = None  # overrides RUNWAYML_MAX_SCENES env when provided
    # Voice options
    tts_provider: str = "elevenlabs"  # "elevenlabs" | "free"
    voice_id: str = "pNInz6obpgDQGcFmaJgB"  # ElevenLabs "Adam" voice ID; ignored when tts_provider="free"
    # Image options
    image_provider: str = "pollinations"  # "pollinations" (free) | "gemini" (paid, requires billing)


class GenerateVideoPlanRequest(BaseModel):
    script: str = ""
    full_script: Optional[str] = None
    hook: str | None = None
    body: str | None = None
    cta: str | None = None
    duration_seconds: int = 45
    scene_mode: str = "stock"


class BatchVideoRequest(BaseModel):
    topics: list[str]
    duration: int = 45
    style: str = "auto"
    niche: str = "general"


@router.get("/video/mode")
async def get_video_mode(current_user: User = Depends(require_full_access_user)):
    dry_run = is_video_dry_run_enabled()
    return {
        "dry_run": dry_run,
        "mode_label": "Dry Run" if dry_run else "Live",
        "spend_protection": {
            "runway": dry_run,
            "elevenlabs": dry_run,
        },
    }


class VideoPreviewRequest(BaseModel):
    script: str
    full_script: Optional[str] = None
    hook: Optional[str] = None
    body: Optional[str] = None
    cta: Optional[str] = None
    duration: int = 45
    niche: str = "general"
    character_source: str = Field(default="generate", pattern="^(generate|upload|preset)$")
    preset_id: Optional[str] = None
    uploaded_image_base64: Optional[str] = None
    scene_mode: str = "stock"  # ai | hybrid | auto | stock — controls credit estimation in preview
    image_provider: str = "pollinations"  # "pollinations" (free) | "gemini" (paid)
    runway_model: str = "gen4.5"  # gen4.5 (12 cr/s) | gen4_turbo (5 cr/s) — drives the preview credit rate (Gate 5)


class GenerateFromPreviewRequest(BaseModel):
    preview_id: str
    approved_scenes: list[dict[str, Any]]
    dry_run: bool = True  # SAFETY: default True — must be explicitly set False for live generation
    script: Optional[str] = None
    full_script: Optional[str] = None
    hook: Optional[str] = None
    body: Optional[str] = None
    cta: Optional[str] = None
    niche: str = "general"
    tts_provider: str = "free"  # "elevenlabs" | "free"
    voice_id: str = "pNInz6obpgDQGcFmaJgB"  # ElevenLabs "Adam"
    confirmed_plan: Optional[dict[str, Any]] = None


class RegenerateSceneImageRequest(BaseModel):
    scene_index: int
    scene_description: str
    character_profile: dict[str, Any] = {}
    image_provider: str = "pollinations"
    variation_token: Optional[str] = None


class SportsMotionPreviewRequest(BaseModel):
    scene_index: int = Field(ge=0)
    image_url: str = Field(min_length=12)
    duration: int = Field(default=3, ge=1, le=8)
    motion_style: str = Field(
        default="slow_zoom",
        pattern="^(slow_zoom|pan_left|pan_right|hold|dramatic_push|crowd_shake|rivalry_faceoff_push|penalty_pressure_zoom|trophy_reveal|stadium_flash)$",
    )
    caption: Optional[str] = None


class RegenerateThumbnailRequest(BaseModel):
    video_id: int
    thumbnail_text: str
    # "portrait" = legacy 1080x1920 overlay (default, unchanged).
    # "shorts_safe" = real-frame 1280x720 with text kept inside the Shorts
    # center-crop band; the result carries a safe-zone report (#144).
    layout: str = Field(default="portrait", pattern="^(portrait|shorts_safe)$")


class SaveVideoEditorRequest(BaseModel):
    video_id: int
    captions: list[dict[str, Any]] = []
    caption_style: dict[str, Any] = {}
    thumbnail_text: Optional[str] = None
    seo: Optional[dict[str, Any]] = None
    platform_meta: Optional[dict[str, Any]] = None


@router.post("/")
async def run_generate(
    input_type: str = Body(..., embed=True),
    content: str = Body(..., embed=True),
    platforms: list = Body(..., embed=True),
    tone: str = Body(..., embed=True),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_full_access_user)
):
    # Check Usage Limits (CMS-driven plan limits + per-user custom override)
    plan_limit = await get_plan_limit(db, current_user.plan)
    effective_limit = current_user.custom_limit if current_user.custom_limit is not None else plan_limit
    if effective_limit is not None and current_user.usage_count >= effective_limit:
        raise HTTPException(
            status_code=429,
            detail={
                "message": "Generation limit reached",
                "plan": current_user.plan,
                "limit": effective_limit,
                "used": current_user.usage_count,
                "upgrade_required": current_user.custom_limit is None and current_user.plan == "free",
            }
        )

    # Content Extraction — raises Exception with user-friendly message on failure
    extracted_text = content
    source_is_youtube = False
    video_metadata = None
    if input_type == "url":
        if not content.startswith("http"):
            raise HTTPException(status_code=400, detail="Please enter a valid URL starting with http:// or https://")

        if is_youtube_url(content):
            # YouTube: extract transcript + metadata
            transcript, yt_error = get_youtube_transcript(content, max_words=4000)
            if yt_error:
                # Save failed record (no credit deducted) then return error
                failed_gen = Generation(
                    user_id=current_user.id,
                    input_type="url",
                    input_content=content,
                    status="failed",
                    error_message=yt_error[:500],
                )
                db.add(failed_gen)
                await db.commit()
                raise HTTPException(status_code=400, detail=f"YouTube transcript error: {yt_error}")
            extracted_text = transcript
            source_is_youtube = True
            video_metadata = await get_video_metadata(content)
        else:
            # Regular URL: scrape article text
            try:
                extracted_text = await extract_content_from_url(content)
            except Exception as e:
                raise HTTPException(status_code=400, detail=str(e))
    else:
        if len(content.strip()) < 50:
            raise HTTPException(status_code=400, detail="Please enter at least 50 characters of text to generate from.")

    # AI Generation wrapped in try/except
    # Inject user's learned voice profile if available
    voice_prefix = ""
    if current_user.voice_learned and current_user.voice_profile:
        try:
            voice_profile = json.loads(current_user.voice_profile)
            voice_prefix = build_voice_prompt(voice_profile)
            print("🎤 Using learned voice profile")
        except Exception:
            print("⚠️ Failed to load voice profile — using default")

    # Inject niche context if available
    niche_context = ""
    if current_user.niche_tags:
        try:
            niche_list = json.loads(current_user.niche_tags)
            if niche_list:
                formatted = ", ".join(niche_list)
                niche_context = f"\n\nAUDIENCE CONTEXT:\nThis content targets the following niches: {formatted}.\nTailor vocabulary, references, examples, and pain points to resonate with this specific audience."
                print(f"🎯 Applying niche context: {formatted}")
        except Exception:
            pass

    # Map simplified platform names to their field names
    # Frontend sends 'reels' and 'shorts', expand to full field names
    REELS_FIELDS = ['reels_title', 'reels_description', 'reels_hashtags']
    SHORTS_FIELDS = ['shorts_title', 'shorts_description', 'shorts_tags']
    
    expanded_platforms = []
    for p in platforms:
        if p == 'reels':
            expanded_platforms.extend(REELS_FIELDS)
        elif p == 'shorts':
            expanded_platforms.extend(SHORTS_FIELDS)
        else:
            expanded_platforms.append(p)
    
    # Always generate Reels + Shorts metadata if not already included
    for field in REELS_FIELDS:
        if field not in expanded_platforms:
            expanded_platforms.append(field)
    for field in SHORTS_FIELDS:
        if field not in expanded_platforms:
            expanded_platforms.append(field)
    
    extended_platforms = expanded_platforms


    try:
        ai_output = ai_generate(extracted_text, extended_platforms, tone, is_youtube=source_is_youtube, voice_prefix=voice_prefix, niche_context=niche_context)
        if source_is_youtube:
            print("[Generate] Using video-enhanced prompt")
        if not ai_output:
            raise Exception("AI returned an empty response")

        # Extract Reels + Shorts metadata
        reels_title = ai_output.get("reels_title") or ""
        reels_description = ai_output.get("reels_description") or ""
        reels_hashtags = ai_output.get("reels_hashtags") or ""
        shorts_title = ai_output.get("shorts_title") or ""
        shorts_description = ai_output.get("shorts_description") or ""
        shorts_tags = ai_output.get("shorts_tags") or ""

        # Gate 4: this endpoint produces TEXT ONLY. The old shadow render
        # (stock-clip fetch + ffmpeg assemble on every /api/generate/ call)
        # is removed — video is produced only through the video endpoints
        # (/api/generate/video/free, /video/generate-from-preview,
        # /api/batch/generate). No stock fetch, no ffmpeg here.
        # Success path — save record and charge credit
        new_gen = Generation(
            user_id=current_user.id,
            input_type=input_type,
            input_content=content,
            twitter_output=ai_output.get("twitter"),
            linkedin_output=ai_output.get("linkedin"),
            tiktok_output=ai_output.get("tiktok"),
            reels_title=reels_title or None,
            reels_description=reels_description or None,
            reels_hashtags=reels_hashtags or None,
            shorts_title=shorts_title or None,
            shorts_description=shorts_description or None,
            shorts_tags=shorts_tags or None,
            status="success",
        )
        current_user.usage_count += 1
        current_user.successful_generations_count = (current_user.successful_generations_count or 0) + 1
        db.add(new_gen)
        await db.commit()
        await db.refresh(new_gen)  # populate new_gen.id

        print(f"   User generation count: {current_user.successful_generations_count}")

        # Clean platforms for hook variations (remove field names, keep primary platforms)
        primary_platforms = [p for p in platforms if p not in ['reels', 'shorts']]

        # Hook variations — single extra Claude call for 5 alternatives per platform
        hook_variations_data = None
        try:
            hook_variations_data = generate_all_hook_variations(
                ai_output=ai_output,
                platforms=primary_platforms,
                reels_title=reels_title or None,
                reels_description=reels_description or None,
                shorts_title=shorts_title or None,
                shorts_description=shorts_description or None,
            )
            if hook_variations_data:
                new_gen.hook_variations = json.dumps(hook_variations_data)
                new_gen.hook_variations_generated = True
                await db.commit()
                print(f"✅ Hook variations saved for {list(hook_variations_data.keys())}")
        except Exception as hook_exc:
            print(f"⚠️ Hook generation failed (non-fatal): {hook_exc}")

        # Voice learning trigger — fires once, after the 3rd successful generation
        voice_just_learned = False
        if should_trigger_voice_learning(current_user):
            print("\n🎓 TRIGGERING VOICE LEARNING...")
            print("=" * 60)

            past_result = await db.execute(
                select(Generation)
                .where(
                    and_(
                        Generation.user_id == current_user.id,
                        Generation.status == "success",
                    )
                )
                .order_by(Generation.created_at.desc())
                .limit(5)
            )
            past_generations = past_result.scalars().all()

            if len(past_generations) >= 3:
                learned_profile = analyze_user_voice(past_generations)
                if learned_profile:
                    current_user.voice_profile = json.dumps(learned_profile)
                    current_user.voice_learned = True
                    current_user.voice_learned_at = datetime.utcnow()
                    await db.commit()
                    voice_just_learned = True
                    print("✅ Voice profile saved to database")
                    print("=" * 60 + "\n")

                    # Non-blocking email notification
                    try:
                        import asyncio
                        from email_service import send_voice_learned_email
                        asyncio.create_task(
                            send_voice_learned_email(current_user.email, current_user.name)
                        )
                    except Exception as email_err:
                        print(f"⚠️ Voice email failed: {email_err}")
                else:
                    print("❌ Voice analysis returned no profile")
                    print("=" * 60 + "\n")
            else:
                print(f"❌ Not enough successful generations ({len(past_generations)}/3)")
                print("=" * 60 + "\n")

        return {
            "success": True,
            "data": {p: ai_output.get(p) for p in ['twitter', 'linkedin', 'tiktok']},
            "reels_title": reels_title,
            "reels_description": reels_description,
            "reels_hashtags": reels_hashtags,
            "shorts_title": shorts_title,
            "shorts_description": shorts_description,
            "shorts_tags": shorts_tags,
            "hook_variations": hook_variations_data,
            "generation_id": new_gen.id,
            "video_metadata": video_metadata,
            "voice_just_learned": voice_just_learned,
            "usage": {
                "used": current_user.usage_count,
                "limit": 5 if current_user.plan == "free" else (30 if current_user.plan == "solo" else 100),
                "plan": current_user.plan,
            },
            "video_file": None,
            "audio_file": None,
        }

    except Exception as exc:
        # Failure path — save failed record, no credit deducted
        failed_gen = Generation(
            user_id=current_user.id,
            input_type=input_type,
            input_content=content,
            status="failed",
            error_message=str(exc)[:500],
        )
        db.add(failed_gen)
        await db.commit()

        return {
            "success": False,
            "error": "Generation failed. Please try again.",
            "credit_deducted": False,
        }

@router.put("/{generation_id}/edit")
async def update_edited_content(
    generation_id: int,
    req: EditContentRequest,
    current_user: User = Depends(require_full_access_user),
    db: AsyncSession = Depends(get_db),
):
    """Save user's edited version of a generated content field."""
    PLATFORM_COLUMN_MAP = {
        "twitter": "twitter_content_edited",
        "linkedin": "linkedin_content_edited",
        "tiktok": "tiktok_content_edited",
        "reels_title": "reels_title_edited",
        "reels_description": "reels_description_edited",
        "reels_hashtags": "reels_hashtags_edited",
        "shorts_title": "shorts_title_edited",
        "shorts_description": "shorts_description_edited",
        "shorts_tags": "shorts_tags_edited",
    }
    if req.platform not in PLATFORM_COLUMN_MAP:
        raise HTTPException(status_code=400, detail="Invalid platform")

    result = await db.execute(
        select(Generation).where(
            and_(
                Generation.id == generation_id,
                Generation.user_id == current_user.id,
            )
        )
    )
    gen = result.scalar_one_or_none()
    if not gen:
        raise HTTPException(status_code=404, detail="Generation not found")

    setattr(gen, PLATFORM_COLUMN_MAP[req.platform], req.edited_content)
    gen.has_edits = True
    gen.last_edited_at = datetime.utcnow()
    await db.commit()

    print(f"✅ Saved {req.platform} edit for generation {generation_id}")
    return {"success": True, "platform": req.platform}


@router.get("/history")
async def get_history(
    current_user: User = Depends(require_full_access_user),
    db: AsyncSession = Depends(get_db)
):
    result = await db.execute(
        select(Generation)
        .where(Generation.user_id == current_user.id)
        .order_by(Generation.created_at.desc())
        .limit(50)
    )
    generations = result.scalars().all()
    return [
        {
            "id": g.id,
            "input_type": g.input_type,
            "input_content": g.input_content,
            "twitter_output": g.twitter_output,
            "linkedin_output": g.linkedin_output,
            "tiktok_output": g.tiktok_output,
            "twitter_content_edited": g.twitter_content_edited,
            "linkedin_content_edited": g.linkedin_content_edited,
            "tiktok_content_edited": g.tiktok_content_edited,
            "has_edits": bool(g.has_edits),
            "reels_title": g.reels_title,
            "reels_description": g.reels_description,
            "reels_hashtags": g.reels_hashtags,
            "reels_title_edited": g.reels_title_edited,
            "reels_description_edited": g.reels_description_edited,
            "reels_hashtags_edited": g.reels_hashtags_edited,
            "shorts_title": g.shorts_title,
            "shorts_description": g.shorts_description,
            "shorts_tags": g.shorts_tags,
            "shorts_title_edited": g.shorts_title_edited,
            "shorts_description_edited": g.shorts_description_edited,
            "shorts_tags_edited": g.shorts_tags_edited,
            "status": g.status or "success",
            "error_message": g.error_message,
            "created_at": g.created_at.isoformat() if g.created_at else None,
        }
        for g in generations
    ]


class ScheduleAutoPostRequest(BaseModel):
    platforms: list
    schedule_time: str
    enabled: bool


@router.post("/{generation_id}/schedule-auto-post")
async def schedule_auto_post(
    generation_id: int,
    request: ScheduleAutoPostRequest,
    current_user: User = Depends(require_full_access_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Schedule automatic posting to social media platforms
    
    Args:
        generation_id: ID of the generation to auto-post
        request: ScheduleAutoPostRequest with platforms, schedule_time, enabled
    """
    
    # Get the generation
    result = await db.execute(
        select(Generation).where(
            and_(
                Generation.id == generation_id,
                Generation.user_id == current_user.id
            )
        )
    )
    generation = result.scalar_one_or_none()
    
    if not generation:
        raise HTTPException(status_code=404, detail="Generation not found")
    
    # Parse schedule time
    try:
        schedule_time_dt = datetime.fromisoformat(request.schedule_time.replace('Z', '+00:00'))
    except:
        raise HTTPException(status_code=400, detail="Invalid schedule time format")
    
    # Update generation with auto-posting config
    generation.auto_post_enabled = request.enabled
    generation.auto_post_platforms = json.dumps(request.platforms)
    generation.auto_post_time = schedule_time_dt
    generation.auto_posted = False
    generation.auto_posted_at = None
    generation.auto_post_results = None
    
    await db.commit()
    
    return {
        "success": True,
        "message": f"Auto-post scheduled for {schedule_time_dt.isoformat()}",
        "platforms": request.platforms
    }


@router.post("/video/free")
async def generate_free_video(
    request: GenerateVideoRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_video_render_access),
):
    authoritative_script = (request.full_script or request.script or "").strip()
    if not authoritative_script and not (request.hook and request.body and request.cta):
        raise HTTPException(status_code=400, detail="Provide either full script or hook/body/cta.")

    parts = parse_script(
        full_script=authoritative_script,
        hook=request.hook,
        body=request.body,
        cta=request.cta,
    )
    confirmed_rows = []
    if request.confirmed_plan and isinstance(request.confirmed_plan, dict):
        maybe_rows = request.confirmed_plan.get("scenes")
        if isinstance(maybe_rows, list):
            confirmed_rows = maybe_rows

    timeline_scenes = scenes_from_rows(confirmed_rows) if confirmed_rows else parse_clip_to_clip_structure(authoritative_script)
    if timeline_scenes:
        duration_seconds = int(max(scene.end for scene in timeline_scenes))
    else:
        duration_seconds = resolve_duration_seconds(parts, request.duration_seconds)
    assert_video_duration_allowed(duration_seconds)
    run_id = new_run_id()
    # Gate 5: the VIDEO_GENERATION_DRY_RUN env brake is NON-OVERRIDABLE.
    # A request that sends dry_run:false while the brake is on used to
    # flip this endpoint live and spend. Now the env brake always wins:
    # the request can ask for dry-run, never for live. (The approved-
    # preview worker already ORs the two flags; this endpoint was the
    # one place a request could override the brake.)
    env_dry_run = is_video_dry_run_enabled()
    dry_run = True if env_dry_run else (request.dry_run if request.dry_run is not None else False)
    requested_scene_mode = (request.scene_mode or os.getenv("VIDEO_SCENE_MODE", "stock") or "stock").strip().lower()
    requested_tts_provider = (request.tts_provider or "free").strip().lower()
    if not dry_run and not is_paid_free_video_provider_enabled():
        if requested_scene_mode not in {"stock"}:
            raise HTTPException(
                status_code=400,
                detail="Free Footage Mode only allows stock footage unless FREE_VIDEO_ALLOW_PAID_PROVIDERS=1.",
            )
        if requested_tts_provider not in {"free", "silent"}:
            raise HTTPException(
                status_code=400,
                detail="Free Footage Mode only allows free or silent TTS unless FREE_VIDEO_ALLOW_PAID_PROVIDERS=1.",
            )

    platform_meta = None
    if request.confirmed_plan and isinstance(request.confirmed_plan, dict):
        platform_meta = request.confirmed_plan.get("platform_meta")



    # Gate 4: acquire the render slot BEFORE burning TTS. Previously TTS
    # ran first and a second concurrent request burned a voiceover and then
    # failed at the slot — wasted spend and a confusing error. The slot is
    # released exactly once on every path after this point: the two early
    # 400s below release explicitly, the render try/except releases on
    # error, and the normal path releases after the try.
    render_token = await acquire_render_slot()

    # --- Generate TTS audio for the script (direct call, robust) ---
    # Batch 2A: FIX - Always use parsed parts to avoid [HOOK][BODY][CTA] markers in TTS
    from routes.voice_gen import generate_voice, VoiceGenRequest
    import os
    import time
    script_text = f"{parts.hook} {parts.body} {parts.cta}"
    audio_path = None
    tts_result = None  # Gate 5: the actual TTS provider (for honest billing)
    use_free_tts = requested_tts_provider == "free"

    if not dry_run:
        quality_issue = _script_quality_issue(script_text)
        if quality_issue:
            await release_render_slot(render_token)
            raise HTTPException(status_code=400, detail=quality_issue)

    if dry_run:
        print("[DRY-RUN] Skipping ElevenLabs TTS in /video/free endpoint.")
    else:
        tts_req = VoiceGenRequest(
            text=script_text,
            voice_id=getattr(request, 'voice_id', 'pNInz6obpgDQGcFmaJgB'),
            force_free=use_free_tts,
            allow_silent=is_silent_fallback_enabled(requested_tts_provider),
        )
        try:
            tts_result = generate_voice(tts_req)
            audio_path = tts_result.audio_file
            print(f"[TTS] Audio file generated: {audio_path} (provider: {getattr(tts_result, 'provider', 'unknown')})")
            if getattr(tts_result, "provider", "") == "silent":
                print(f"[TTS] Silent fallback selected: {getattr(tts_result, 'warning', '')}")
        except Exception as e:
            print(f"[TTS] Voice generation failed: {e}")
            audio_path = None

    # --- Ensure audio file exists and is valid ---
    if not dry_run and not _is_valid_audio_file(audio_path):
        print(f"[TTS] Audio file missing/invalid: {audio_path}")
        audio_path = None

    audio_warning = None
    if not dry_run and not audio_path and is_silent_fallback_enabled(requested_tts_provider):
        audio_warning = "Audio was not generated; explicit silent fallback was used."

    if not dry_run and is_audio_required_enabled() and not audio_path and not is_silent_fallback_enabled(requested_tts_provider):
        await release_render_slot(render_token)
        raise HTTPException(
            status_code=400,
            detail=(
                "Voice generation failed, so rendering was stopped to avoid silent output and unnecessary cost. "
                "Please retry with Free TTS or check ElevenLabs setup."
            ),
        )

    try:
        scenes = timeline_scenes or build_scene_plan(parts, duration_seconds=duration_seconds)
        for scene in scenes:
            _log_scene_text_check(
                scene_idx=getattr(scene, "idx", 0),
                subtitle=getattr(scene, "subtitle", "") or getattr(scene, "source_text", ""),
                on_screen_text=getattr(scene, "on_screen_text", "") or getattr(scene, "subtitle", ""),
                visual_description=getattr(scene, "visual_description", ""),
            )
        # Accept scene_mode from request, fallback to env default
        scene_mode = "stock" if dry_run else requested_scene_mode
        available_credits = float(os.getenv("RUNWAYML_AVAILABLE_CREDITS", "750"))
        # Derive max_scenes from scene_mode if not explicitly set:
        # ai=all scenes, auto/hybrid=3, stock=0
        if request.max_scenes is not None:
            effective_max_scenes = request.max_scenes
        elif scene_mode == "ai":
            effective_max_scenes = len(scenes)  # unlimited — all scenes use Runway
        elif scene_mode in ("auto", "hybrid"):
            effective_max_scenes = 3
        else:
            effective_max_scenes = 0
        scenes = await run_with_render_timeout(
            fetch_scene_clips(
                scenes,
                run_id=run_id,
                mode=scene_mode,
                available_credits=available_credits,
                runway_model=request.runway_model,
                max_scenes=effective_max_scenes,
            )
        )
        if not audio_path:
            print("[TTS] No valid audio file, video will be silent.")
        render_result = await run_with_render_timeout(
            asyncio.to_thread(assemble_video, scenes, run_id=run_id, audio_path=audio_path)
        )
    except RuntimeError as exc:
        await release_render_slot(render_token)
        print(f"[VIDEO] Runtime error: {exc}")
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        await release_render_slot(render_token)
        print(f"[VIDEO] Exception: {exc}")
        raise HTTPException(status_code=500, detail=f"Video generation failed: {str(exc)}")
    await release_render_slot(render_token)

    ffmpeg_warning = render_result.get("ffmpeg_error")
    filename = Path(render_result["video_path"]).name
    video_path = Path(render_result["video_path"])
    thumbnail_path = render_result.get("thumbnail_path")

    # Gate 5 — cost integrity (all spend goes through record_costs(),
    # utils/cost.py; the Generation columns are its rollup, never
    # written directly):
    #   * Runway planned = the pre-call estimate (scene credits_cost).
    #     Runway ACTUAL = the credits of the scenes whose clip really
    #     came from Runway — a scene that fell back to stock cost 0
    #     even though its planned figure is nonzero. In dry-run the
    #     actual is 0 by construction (scene_mode is forced to stock).
    #   * ElevenLabs planned = the script length when ElevenLabs was
    #     requested. ElevenLabs ACTUAL = the script length ONLY when
    #     the voice that was actually delivered came from ElevenLabs —
    #     free TTS (Edge/gTTS/pyttsx3/silent) records 0. The old code
    #     billed len(script_text) for every non-dry-run generation,
    #     including free-TTS ones.
    runway_credits_planned = round(
        sum(float(getattr(s, "credits_cost", 0.0) or 0.0) for s in scenes), 2
    )
    runway_credits_used = (
        0.0 if dry_run else runway_actual_credits(scenes)
    )
    elevenlabs_chars_planned = elevenlabs_chars_for(
        text=script_text, requested_provider=requested_tts_provider
    )
    elevenlabs_chars = elevenlabs_chars_for(
        text=script_text,
        requested_provider=requested_tts_provider,
        actual_provider=getattr(tts_result, "provider", None)
        if tts_result is not None
        else None,
        dry_run=dry_run,
    )
    runway_cost = runway_cost_usd(runway_credits_used)
    elevenlabs_cost = elevenlabs_cost_usd(elevenlabs_chars)
    total_cost = round(runway_cost + elevenlabs_cost, 4)

    seo_metadata = None
    try:
        seo_metadata = await generate_youtube_metadata(
            script=script_text,
            niche=request.niche or "general",
            duration=duration_seconds,
        )
    except Exception as seo_exc:
        print(f"[SEO] Metadata generation failed (non-fatal): {seo_exc}")
    
    # Rename video file with SEO title for easy social media posting
    if seo_metadata and isinstance(seo_metadata, dict) and seo_metadata.get("title"):
        seo_title = _strip_unwanted_year_tokens(seo_metadata.get("title", ""), script_text=script_text or "")
        seo_metadata["title"] = seo_title
        # Sanitize filename: keep alphanumeric, hyphens, underscores; replace spaces with hyphens
        safe_title = re.sub(r'[^a-zA-Z0-9\-_]', '', seo_title.replace(" ", "-").replace("_", "-"))[:50]
        safe_title = re.sub(r'-+', '-', safe_title).strip('-')
        if safe_title:
            new_filename = f"{safe_title}.mp4"
            new_video_path = video_path.parent / new_filename
            try:
                video_path.rename(new_video_path)
                filename = new_filename
                video_path = new_video_path
                print(f"[VIDEO] Renamed to: {filename}")
            except Exception as rename_exc:
                print(f"[VIDEO] Could not rename file (continuing with original): {rename_exc}")

    # Rename thumbnail to match video filename; re-render with bold title overlay
    if thumbnail_path and Path(thumbnail_path).exists():
        expected_thumb = str(video_path).replace(".mp4", ".jpg")
        if thumbnail_path != expected_thumb:
            try:
                Path(thumbnail_path).rename(expected_thumb)
                thumbnail_path = expected_thumb
            except Exception:
                pass  # retain original path if rename fails
        raw_thumb_text = (
            (seo_metadata or {}).get("thumbnail_text")
            or (seo_metadata or {}).get("title")
            or ""
        )
        raw_thumb_text = _strip_unwanted_year_tokens(raw_thumb_text, script_text=script_text or "")
        if isinstance(seo_metadata, dict) and (seo_metadata.get("thumbnail_text") or ""):
            seo_metadata["thumbnail_text"] = raw_thumb_text
        title_for_thumb = _prepare_thumbnail_text(raw_thumb_text, script_text=script_text)
        if title_for_thumb and Path(video_path).exists():
            try:
                thumbnail_path = render_thumbnail(str(video_path), title_for_thumb, thumbnail_path)
            except Exception as thumb_exc:
                print(f"[THUMBNAIL] Styled overlay failed (non-fatal): {thumb_exc}")

    stored_video_file, stored_thumb_file = _organize_run_assets(
        run_id=run_id,
        video_path=video_path,
        thumbnail_path=thumbnail_path,
        audio_path=audio_path,
        title=_strip_unwanted_year_tokens(
            (seo_metadata or {}).get("title") if isinstance(seo_metadata, dict) else None,
            script_text=script_text or "",
        ),
    )
    filename = stored_video_file
    thumbnail_path = stored_thumb_file

    generation = Generation(
        user_id=current_user.id,
        input_type="video",
        input_content=(request.script or "")[:5000],
        status="success",
        video_run_id=run_id,
        video_file=filename,
        video_duration_seconds=duration_seconds,
        video_thumbnail=thumbnail_path,
        video_scenes_json=json.dumps(make_scene_response(scenes)),
        video_plan_json=json.dumps(request.confirmed_plan) if request.confirmed_plan else None,
        video_platform_meta_json=json.dumps(platform_meta) if platform_meta else None,
        reels_title=(platform_meta or {}).get("reels", {}).get("title") if isinstance(platform_meta, dict) else None,
        reels_description=(platform_meta or {}).get("reels", {}).get("description") if isinstance(platform_meta, dict) else None,
        reels_hashtags=(platform_meta or {}).get("reels", {}).get("hashtags") if isinstance(platform_meta, dict) else None,
        shorts_title=(platform_meta or {}).get("youtube_shorts", {}).get("title") if isinstance(platform_meta, dict) else None,
        shorts_description=(platform_meta or {}).get("youtube_shorts", {}).get("description") if isinstance(platform_meta, dict) else None,
        shorts_tags=(platform_meta or {}).get("youtube_shorts", {}).get("hashtags") if isinstance(platform_meta, dict) else None,
        tiktok_output=(platform_meta or {}).get("tiktok") if isinstance(platform_meta, dict) else None,
        seo_title=(seo_metadata or {}).get("title") if isinstance(seo_metadata, dict) else None,
        seo_description=(seo_metadata or {}).get("description") if isinstance(seo_metadata, dict) else None,
        seo_tags=json.dumps((seo_metadata or {}).get("tags", [])) if isinstance(seo_metadata, dict) else None,
        seo_hashtags=json.dumps((seo_metadata or {}).get("hashtags", [])) if isinstance(seo_metadata, dict) else None,
        thumbnail_text=(seo_metadata or {}).get("thumbnail_text") if isinstance(seo_metadata, dict) else None,
        runway_credits_used=runway_credits_used,
        elevenlabs_credits_used=elevenlabs_chars,
        total_cost_usd=total_cost,
        error_message=audio_warning,
    )
    db.add(generation)
    # Gate 5: the ledger is the record of spend — flush for the id,
    # record both providers (planned + actual), then commit once. The
    # Generation cost fields above are the actuals; record_costs()
    # re-syncs them from the ledger as its rollup.
    await db.flush()
    await record_costs(
        db,
        generation=generation,
        provider="runway",
        resource=f"runway video generation ({len(scenes)} scenes, {request.runway_model})",
        credits_planned=runway_credits_planned,
        cost_usd_planned=runway_cost_usd(runway_credits_planned),
        credits_actual=runway_credits_used,
        cost_usd_actual=runway_cost,
    )
    await record_costs(
        db,
        generation=generation,
        provider="elevenlabs",
        resource=f"elevenlabs tts ({elevenlabs_chars_planned} chars)",
        credits_planned=elevenlabs_chars_planned,
        cost_usd_planned=elevenlabs_cost_usd(elevenlabs_chars_planned),
        credits_actual=elevenlabs_chars,
        cost_usd_actual=elevenlabs_cost,
    )
    await db.commit()
    await db.refresh(generation)

    return {
        "success": True,
        "dry_run": dry_run,
        "generation_id": generation.id,
        "run_id": run_id,
        "duration_seconds": duration_seconds,
        "parts": {
            "hook": parts.hook,
            "body": parts.body,
            "cta": parts.cta,
        },
        "scenes": make_scene_response(scenes),
        "download_url": f"/api/generate/video/download/{quote(str(filename), safe='/')}",
        "preview_url": f"/api/generate/video/download/{quote(str(filename), safe='/')}",
        "platform_meta": platform_meta,
        "seo": seo_metadata,
        "thumbnail_path": thumbnail_path,
        "thumbnail_url": f"/api/generate/video/thumbnail/{quote(str(_relative_generated_asset_path(thumbnail_path) or ''), safe='/')}" if thumbnail_path else None,
        "costs": {
            "runway_credits_used": runway_credits_used,
            "runway_cost_usd": round(runway_cost, 4),
            "elevenlabs_chars_used": elevenlabs_chars,
            "elevenlabs_cost_usd": round(elevenlabs_cost, 4),
            "total_cost_usd": total_cost,
        },
        "scene_strategy": [
            {
                "scene": s.idx,
                "part": s.part,
                "use_runway": bool(getattr(s, "use_runway", False)),
                "credits_cost": float(getattr(s, "credits_cost", 0.0) or 0.0),
                "reason": getattr(s, "allocation_reason", ""),
            }
            for s in scenes
        ],
        "warning": "Rendered without burned subtitles because ffmpeg subtitle step failed."
        if ffmpeg_warning else None,
    }


@router.post("/video/plan")
async def plan_video_content(
    request: GenerateVideoPlanRequest,
    current_user: User = Depends(require_full_access_user),
):
    script_seed = (request.full_script or request.script or "").strip()
    if not script_seed and request.hook and request.body and request.cta:
        script_seed = f"[HOOK]\n{request.hook.strip()}\n\n[BODY]\n{request.body.strip()}\n\n[CTA]\n{request.cta.strip()}".strip()

    if len(script_seed) < 20:
        raise HTTPException(status_code=400, detail="Please provide a fuller script or hook/body/cta.")

    seed_parts = parse_script(
        full_script=script_seed,
        hook=request.hook,
        body=request.body,
        cta=request.cta,
    )
    timeline_scenes = parse_clip_to_clip_structure(script_seed)

    if timeline_scenes:
        hook = timeline_scenes[0].subtitle if timeline_scenes else seed_parts.hook
        cta = timeline_scenes[-1].subtitle if timeline_scenes else seed_parts.cta
        body_lines = [s.subtitle for s in timeline_scenes[1:-1] if s.subtitle]
        body = " ".join(body_lines).strip() or seed_parts.body
        duration_seconds = int(max(scene.end for scene in timeline_scenes))

        return {
            "success": True,
            "duration_seconds": duration_seconds,
            "final_script": script_seed,
            "full_script": script_seed,
            "hook": hook,
            "body": body,
            "cta": cta,
            "retention_notes": ["Using provided clip-to-clip structure exactly as timeline."],
            "scenes": make_scene_response(timeline_scenes),
            "platform_meta": {
                "youtube_shorts": {"title": "", "description": "", "hashtags": ""},
                "reels": {"title": "", "description": "", "hashtags": ""},
                "tiktok": {"title": "", "description": "", "hashtags": ""},
            },
        }

    duration_seconds = resolve_duration_seconds(seed_parts, request.duration_seconds)

    # Gate 5: dry-run makes ZERO paid calls. With the env brake on, the
    # Claude plan call is skipped — planned stays empty, so the code
    # below falls back to the local parse_script + build_scene_plan
    # path (hook/body/cta from the request, empty platform_meta).
    if is_video_dry_run_enabled():
        planned = {}
    else:
        try:
            planned = generate_video_plan(script_seed, duration_seconds=duration_seconds)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Video planning failed: {str(exc)}")

    final_script = (planned.get("final_script") or script_seed).strip()
    hook = (planned.get("hook") or request.hook or "").strip()
    body = (planned.get("body") or request.body or "").strip()
    cta = (planned.get("cta") or request.cta or "").strip()

    if not (hook and body and cta):
        parsed = parse_script(final_script, hook=hook or None, body=body or None, cta=cta or None)
        hook, body, cta = parsed.hook, parsed.body, parsed.cta

    scenes = planned.get("scenes")
    if not isinstance(scenes, list) or not scenes:
        scenes = make_scene_response(
            build_scene_plan(
                parse_script(final_script, hook=hook, body=body, cta=cta),
                duration_seconds=duration_seconds,
                stock_mode=request.scene_mode == "stock",
            )
        )
    elif request.scene_mode == "stock":
        scenes = apply_stock_hook_framework_to_scene_rows(scenes, hook or seed_parts.hook or "")

    platform_meta = planned.get("platform_meta") if isinstance(planned.get("platform_meta"), dict) else {
        "youtube_shorts": {"title": "", "description": "", "hashtags": ""},
        "reels": {"title": "", "description": "", "hashtags": ""},
        "tiktok": {"title": "", "description": "", "hashtags": ""},
    }

    return {
        "success": True,
        "duration_seconds": duration_seconds,
        "final_script": final_script,
        "full_script": final_script,
        "hook": hook,
        "body": body,
        "cta": cta,
        "retention_notes": planned.get("retention_notes") or [],
        "scenes": scenes,
        "platform_meta": platform_meta,
    }


def _image_from_data_url(data_url: str):
    if not data_url:
        raise ValueError("Invalid image data URL")

    if str(data_url).startswith("http://") or str(data_url).startswith("https://"):
        try:
            response = httpx.get(str(data_url), timeout=10.0)
            response.raise_for_status()
            binary = response.content
        except Exception as exc:
            raise ValueError(f"Invalid remote image URL: {exc}")
    else:
        if "," not in data_url:
            raise ValueError("Invalid image data URL")
        payload = data_url.split(",", 1)[1]
        binary = base64.b64decode(payload)

    from PIL import Image

    return Image.open(io.BytesIO(binary)).convert("RGB")


def _normalize_scene_duration(value: Any, default: float = 3.0) -> float:
    try:
        val = float(value or default)
    except Exception:
        return float(default)
    return max(1.2, min(5.0, val))
_pexels_thumb_cache: dict[str, tuple[float, str]] = {}  # query → (expires, img_url)
_thumb_luma_cache: dict[str, tuple[float, float]] = {}  # img_url -> (expires, luma)


async def _get_stock_thumbnail(scene_description: str) -> str:
    """Fetch a real Pexels video thumbnail image URL for stock-mode preview scenes.
    Falls back to a Pexels search page URL if the API key is missing or the call fails.
    Results are cached in-process for 1 hour to avoid hammering the API during batch preview."""
    import urllib.parse
    words = re.findall(r"[a-zA-Z0-9]+", (scene_description or "").lower())
    stop = {"a", "an", "the", "is", "in", "on", "at", "to", "for", "of", "and", "or", "with", "that", "this", "are", "was", "be"}
    avoid_dark = {
        "dark", "black", "night", "shadow", "silhouette", "background", "gradient",
        "text", "animation", "graphics", "symbol", "symbols", "neon", "overlay",
    }
    keywords = [w for w in words if len(w) > 3 and w not in stop and w not in avoid_dark][:4]
    if not keywords:
        keywords = ["business", "technology", "person"]
    query = " ".join(keywords)

    # Return cached thumbnail if still fresh
    cached = _pexels_thumb_cache.get(query)
    if cached and _time.time() < cached[0]:
        return cached[1]

    api_key = os.getenv("PEXELS_API_KEY", "").strip()
    if api_key:
        try:
            async def _thumbnail_luma(img_url: str) -> float:
                cached_luma = _thumb_luma_cache.get(img_url)
                if cached_luma and _time.time() < cached_luma[0]:
                    return cached_luma[1]
                try:
                    async with httpx.AsyncClient(timeout=6.0) as img_client:
                        img_res = await img_client.get(img_url)
                        img_res.raise_for_status()
                    from PIL import Image, ImageStat
                    img = Image.open(io.BytesIO(img_res.content)).convert("L")
                    luma = float(ImageStat.Stat(img).mean[0])
                except Exception:
                    luma = 255.0
                _thumb_luma_cache[img_url] = (_time.time() + 3600.0, luma)
                return luma

            async with httpx.AsyncClient(timeout=6.0) as client:
                res = await client.get(
                    "https://api.pexels.com/v1/videos/search",
                    headers={"Authorization": api_key},
                    params={"query": query, "per_page": 8, "orientation": "portrait"},
                )
                if res.status_code == 200:
                    videos = res.json().get("videos", [])
                    if videos:
                        best_url = ""
                        best_score = float("inf")
                        min_luma = float(os.getenv("PREVIEW_THUMB_MIN_LUMA", "48"))
                        query_tokens = set(keywords)
                        learning_intent = bool(query_tokens.intersection({"ai", "learn", "learning", "beginner", "guide", "tutorial", "master", "prompt"}))
                        off_topic_tokens = {"traffic", "highway", "city", "road", "car", "street", "bridge", "building", "night", "skyline"}
                        for idx, v in enumerate(videos[:8]):
                            img_url = (v.get("image") or "").strip()
                            if not img_url:
                                continue
                            luma = await _thumbnail_luma(img_url)
                            meta_blob = " ".join([
                                str(v.get("url", "")),
                                str((v.get("user") or {}).get("name", "")),
                            ]).lower()
                            off_topic_overlap = sum(1 for t in off_topic_tokens if t in meta_blob)
                            # Prefer bright but not overexposed images; penalize dark thumbnails heavily.
                            dark_penalty = 800.0 if luma < min_luma else 0.0
                            luma_target_penalty = abs(145.0 - luma)
                            rank_penalty = idx * 6.0
                            intent_penalty = (off_topic_overlap * 45.0) if learning_intent else 0.0
                            score = dark_penalty + luma_target_penalty + rank_penalty + intent_penalty
                            if score < best_score:
                                best_score = score
                                best_url = img_url
                        if best_url:
                            _pexels_thumb_cache[query] = (_time.time() + 3600.0, best_url)
                            return best_url
        except Exception:
            pass  # fall through to placeholder

    # Fallback: static Pexels search page URL (no auth required)
    encoded = urllib.parse.quote(query)
    fallback = f"https://images.pexels.com/photos/search?q={encoded}&preview=true"
    _pexels_thumb_cache[query] = (_time.time() + 300.0, fallback)  # cache fallbacks for 5 min only
    return fallback


def _slugify(value: str, max_len: int = 60) -> str:
    text = re.sub(r"[^a-zA-Z0-9\-\s_]", "", str(value or "")).strip().replace("_", "-")
    text = re.sub(r"\s+", "-", text)
    text = re.sub(r"-+", "-", text).strip("-")
    if not text:
        return ""
    return text[:max_len]


def _strip_unwanted_year_tokens(text: Optional[str], *, script_text: str) -> str:
    """
    Deterministically remove injected years (e.g. "2024") unless they appear in the script input.

    Used for SEO title / thumbnail text and any slug/rename inputs so filenames don't drift to stale years.
    """
    raw = str(text or "").strip()
    if not raw:
        return ""

    allowed_years = set(re.findall(r"\b(?:19|20)\d{2}\b", str(script_text or "")))

    def _repl(match: re.Match) -> str:
        year = match.group(0)
        return year if year in allowed_years else ""

    cleaned = re.sub(r"\b(?:19|20)\d{2}\b", _repl, raw)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    cleaned = re.sub(r"\s*[-–—]\s*$", "", cleaned).strip()
    cleaned = re.sub(r"^\s*[-–—]\s*", "", cleaned).strip()
    return cleaned


def _prepare_thumbnail_text(raw_title: str, script_text: Optional[str] = None) -> str:
    title_for_thumb = (raw_title or "").strip()
    if title_for_thumb:
        first_phrase = re.split(r"[?!.]", title_for_thumb)[0].strip()
        words = first_phrase.split()
        title_for_thumb = " ".join(words[:7]) if len(words) > 7 else (first_phrase or title_for_thumb)

    # If title is generic, append learning intent for educational scripts.
    script_tokens = set(re.findall(r"[a-zA-Z]{3,}", (script_text or "").lower()))
    title_tokens = set(re.findall(r"[a-zA-Z]{3,}", title_for_thumb.lower()))
    learning_signal = {"beginner", "beginners", "guide", "learn", "learning", "day", "days", "master"}

    if script_tokens.intersection(learning_signal) and not title_tokens.intersection(learning_signal):
        if title_for_thumb:
            title_for_thumb = f"{title_for_thumb} BEGINNER GUIDE"
        else:
            title_for_thumb = "BEGINNER AI GUIDE"

    title_for_thumb = re.sub(r"\s+", " ", title_for_thumb).strip()
    words = title_for_thumb.split()
    return " ".join(words[:9]) if len(words) > 9 else title_for_thumb


def _relative_generated_asset_path(path_value: Optional[str]) -> Optional[str]:
    return relative_generated_path(path_value)


def _organize_run_assets(
    *,
    run_id: str,
    video_path: Path,
    thumbnail_path: Optional[str],
    audio_path: Optional[str] = None,
    title: Optional[str],
) -> tuple[str, Optional[str]]:
    generated_root_path = generated_root()
    raw_dir = generated_root_path / "raw"
    temp_dir = generated_root_path / "temp"
    cache_dir = generated_root_path / "cache"

    title_slug = _slugify(title or "", max_len=48)
    folder_name = f"{title_slug}-{run_id}" if title_slug else run_id
    run_dir = generated_root_path / folder_name
    run_dir.mkdir(parents=True, exist_ok=True)

    final_video_name = f"{title_slug}.mp4" if title_slug else f"{run_id}.mp4"
    final_video_path = run_dir / final_video_name

    try:
        video_path.replace(final_video_path)
    except Exception:
        final_video_path.write_bytes(video_path.read_bytes())
        try:
            video_path.unlink(missing_ok=True)
        except Exception:
            pass

    final_thumb_rel = None
    if thumbnail_path:
        thumb_src = Path(thumbnail_path)
        if thumb_src.exists():
            final_thumb_name = f"{title_slug}.jpg" if title_slug else f"{run_id}.jpg"
            final_thumb_path = run_dir / final_thumb_name
            try:
                thumb_src.replace(final_thumb_path)
            except Exception:
                final_thumb_path.write_bytes(thumb_src.read_bytes())
                try:
                    thumb_src.unlink(missing_ok=True)
                except Exception:
                    pass
            final_thumb_rel = str(final_thumb_path.relative_to(generated_root_path)).replace("\\", "/")

    safe_move_into_run_dir(audio_path, run_dir, "audio")

    for src_dir, label in ((raw_dir, "raw"), (temp_dir, "temp"), (cache_dir, "cache")):
        if not src_dir.exists():
            continue
        target = run_dir / label
        moved_any = False
        for path in src_dir.glob(f"{run_id}*"):
            target.mkdir(parents=True, exist_ok=True)
            moved_any = True
            dest = target / path.name
            try:
                path.replace(dest)
            except Exception:
                try:
                    if path.is_file():
                        dest.write_bytes(path.read_bytes())
                        path.unlink(missing_ok=True)
                except Exception:
                    pass
        if moved_any and not any(target.iterdir()):
            try:
                target.rmdir()
            except Exception:
                pass

    rel_video = str(final_video_path.relative_to(generated_root_path)).replace("\\", "/")
    return rel_video, final_thumb_rel
async def generate_character_profile(script: str, niche: str) -> dict[str, Any]:
    prompt = f"""Analyze this short-video script and return only valid JSON.

SCRIPT:
{script}

NICHE: {niche}

Return keys:
- age: one of [20s, 30s, 40s, 50s]
- gender: one of [male, female, non-binary]
- ethnicity: one of [caucasian, african, asian, hispanic, middle-eastern, mixed]
- hair: short plain descriptor
- clothing: short plain descriptor
- expression: one of [friendly, serious, neutral, excited]
- type: short descriptor like "professional person"
- style: short descriptor like "photorealistic"
"""

    try:
        response = anthropic_client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=400,
            messages=[{"role": "user", "content": prompt}],
        )
        profile_text = (response.content[0].text or "").strip()
        if profile_text.startswith("```"):
            profile_text = profile_text.strip("`")
            profile_text = profile_text.replace("json", "", 1).strip()
        parsed = json.loads(profile_text)
        if not isinstance(parsed, dict):
            raise ValueError("Profile is not an object")
        return parsed
    except Exception:
        return {
            "age": "30s",
            "gender": "female",
            "ethnicity": "mixed",
            "hair": "short dark",
            "clothing": "business casual",
            "expression": "friendly",
            "type": "professional person",
            "style": "photorealistic",
        }


@router.post("/video/preview")
async def generate_video_preview(
    request: VideoPreviewRequest,
    current_user: User = Depends(require_full_access_user),
):
    authoritative_script = (request.full_script or request.script or "").strip()
    if not authoritative_script and request.hook and request.body and request.cta:
        authoritative_script = f"[HOOK]\n{request.hook.strip()}\n\n[BODY]\n{request.body.strip()}\n\n[CTA]\n{request.cta.strip()}".strip()

    if not authoritative_script:
        raise HTTPException(status_code=400, detail="Provide an updated script or hook/body/cta before generating preview.")

    # Gate 5: dry-run makes ZERO paid calls. With the env brake on,
    # the Claude plan call is skipped entirely — the local
    # parse_script + build_scene_plan fallback below builds the scenes
    # instead (same fallback the endpoint already uses when Claude
    # returns no scenes).
    env_dry_run = is_video_dry_run_enabled()
    if env_dry_run:
        plan = {}
    else:
        try:
            plan = generate_video_plan(script=authoritative_script, duration_seconds=request.duration)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Video planning failed: {str(exc)}")

    scenes = plan.get("scenes") if isinstance(plan, dict) else None
    if not isinstance(scenes, list) or not scenes:
        parsed = parse_script(
            authoritative_script,
            hook=request.hook,
            body=request.body,
            cta=request.cta,
        )
        fallback = build_scene_plan(
            parsed,
            duration_seconds=request.duration,
            stock_mode=request.scene_mode == "stock",
        )
        scenes = make_scene_response(fallback)
    elif request.scene_mode == "stock":
        scenes = apply_stock_hook_framework_to_scene_rows(
            scenes,
            request.hook or (request.full_script or request.script or ""),
        )

    if request.scene_mode == "stock" or env_dry_run:
        # In stock mode: no character or AI images needed — skip expensive AI calls.
        # Gate 5: dry-run uses this branch too, so no character profile
        # is generated via Claude (generate_character_profile) and no
        # Gemini/HuggingFace image is fetched below.
        character_profile = {
            "type": "professional person",
            "style": "photorealistic",
            "source": "stock_mode_skip",
        }
    elif request.character_source == "generate":
        character_profile = await generate_character_profile(authoritative_script, request.niche)
    elif request.character_source == "preset":
        character_profile = {"source": "preset", "character_id": request.preset_id}
    else:
        character_profile = {"source": "upload"}

    uploaded_image = None
    if request.uploaded_image_base64:
        try:
            uploaded_image = base64.b64decode(request.uploaded_image_base64)
        except Exception:
            uploaded_image = None

    char_manager = CharacterManager()
    preview_scenes = []
    for i, scene in enumerate(scenes):
        caption_text = scene.get("subtitle") or scene.get("source_text") or ""
        scene_description = scene.get("visual_description") or "Presenter speaking to camera"
        scene_duration = _normalize_scene_duration(scene.get("end", 5) - scene.get("start", 0), default=5)

        # In stock mode no runway credits are consumed and no character image is needed —
        # stock footage is chosen during full generation, not preview.
        # Gate 5: the rate comes from the REQUESTED model at its REAL
        # rate (gen4.5 12 cr/s, gen4_turbo 5 cr/s — see
        # utils.runwayml_client.RUNWAY_CREDITS_PER_SECOND). The old code
        # hardcoded 12 for everything, overstating a turbo preview 2.4x.
        credits_per_sec = RUNWAY_CREDITS_PER_SECOND.get(
            (request.runway_model or "gen4.5"), 12
        )
        # Gate 5: in dry-run the stock branch is forced (see above) —
        # 0 credits and a free Pexels thumbnail, never a Gemini /
        # HuggingFace character image.
        if request.scene_mode == "stock" or env_dry_run:
            method = "stock"
            credits_cost = 0
            # Fetch real Pexels thumbnail (async, cached 1h) -- no AI calls in stock mode
            stock_thumb = await _get_stock_thumbnail(scene_description)
            image_result = {
                "image_url": stock_thumb,
                "provider": "stock_preview",
                "credits_used": 0,
            }
        else:
            method = "image_to_video" if i == 0 else "extend"
            credits_cost = scene_duration * credits_per_sec
            image_result = await char_manager.get_character_image_result(
                source=request.character_source if i == 0 else "generate",
                scene_description=scene_description,
                character_id=request.preset_id,
                uploaded_image=uploaded_image,
                character_profile=character_profile,
                image_provider=request.image_provider,
                variation_token=f"preview-scene-{i}",
            )

        preview_scenes.append(
            {
                "id": f"scene_{i}",
                "scene_index": i,
                "scene_type": scene.get("part") or "body",
                "description": scene_description,
                "caption_text": caption_text,
                "duration": scene_duration,
                "image_url": image_result["image_url"],
                "image_provider": image_result.get("provider"),
                "image_prompt": image_result.get("prompt_used"),
                "image_alternatives": [image_result["image_url"]],
                "method": method,
                "credits_cost": credits_cost,
                "character_source": request.character_source,
                "character_profile": character_profile,
            }
        )

    # Gate 5: total credits are summed exactly (a per-scene int() cast
    # silently truncated fractional scene costs, e.g. 12.5 -> 12).
    total_credits = round(
        sum(float(s["credits_cost"]) for s in preview_scenes), 2
    )
    elevenlabs_cost = (len(authoritative_script) / 1000.0) * 0.30
    # Gate 5: can_afford compares credits to credits. The old formula
    # subtracted usage_count — a count of GENERATIONS — from 750, a
    # credit balance: subtracting a generation count from a credit
    # balance is a unit error (a user with 100 past generations "lost"
    # 100 credits they never spent). The budget is the Runway credit
    # allowance (RUNWAYML_AVAILABLE_CREDITS, default 750) — the same
    # budget /video/free already uses.
    available_credits = float(os.getenv("RUNWAYML_AVAILABLE_CREDITS", "750"))

    return {
        "preview_id": str(uuid.uuid4()),
        "scenes": preview_scenes,
        "character_profile": character_profile,
        "estimated_cost": {
            "credits": total_credits,
            "credits_available": available_credits,
            "usd": round(total_credits * 0.01, 4),
            "elevenlabs_usd": round(elevenlabs_cost, 4),
            "total_usd": round((total_credits * 0.01) + elevenlabs_cost, 4),
        },
        "can_afford": total_credits <= available_credits,
        "instructions": "Review scenes, edit text, reorder, then approve for generation.",
    }


@router.post("/regenerate-scene-image")
async def regenerate_scene_image(
    request: RegenerateSceneImageRequest,
    current_user: User = Depends(require_full_access_user),
):
    manager = CharacterManager()
    result = await manager.get_character_image_result(
        source="generate",
        scene_description=request.scene_description,
        character_profile=request.character_profile,
        image_provider=request.image_provider,
        variation_token=request.variation_token,
    )
    return {
        "scene_index": request.scene_index,
        "image_url": result["image_url"],
        "provider": result.get("provider"),
        "prompt_used": result.get("prompt_used"),
    }


async def _load_motion_preview_image_bytes(image_url: str) -> bytes:
    value = (image_url or "").strip()
    if value.startswith("data:image/"):
        try:
            _, encoded = value.split(",", 1)
            return base64.b64decode(encoded)
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Invalid image data URL.") from exc

    if value.startswith("http://") or value.startswith("https://"):
        try:
            async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
                response = await client.get(value)
                response.raise_for_status()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Could not fetch scene image for local motion preview.") from exc

        content_type = response.headers.get("content-type", "")
        if "image" not in content_type.lower():
            raise HTTPException(status_code=400, detail="Motion preview source must be an image.")
        if len(response.content) > 12 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="Scene image is too large for local motion preview.")
        return response.content

    raise HTTPException(status_code=400, detail="Motion preview requires a generated image URL.")


def _render_local_motion_preview(
    *,
    image_bytes: bytes,
    run_dir: Path,
    scene_index: int,
    duration: int,
    motion_style: str,
) -> Path:
    from PIL import Image, ImageOps
    import numpy as np
    from moviepy.editor import VideoClip

    target_size = (1080, 1920)
    source = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    base = ImageOps.fit(source, target_size, method=Image.Resampling.LANCZOS)
    source.close()

    source_path = run_dir / f"scene{scene_index + 1}_source.jpg"
    output_path = run_dir / f"scene{scene_index + 1}_motion_preview.mp4"
    base.save(source_path, quality=92)

    def make_frame(t: float):
        progress = min(1.0, max(0.0, float(t) / max(0.1, float(duration))))
        pulse = np.sin(progress * np.pi)
        flash = 1.0
        y_bias = 0.0
        shake_x = 0.0
        shake_y = 0.0

        if motion_style == "hold":
            zoom = 1.0
            x_bias = 0.0
        elif motion_style == "pan_left":
            zoom = 1.02 + (0.08 * progress)
            x_bias = 0.5 - progress
        elif motion_style == "pan_right":
            zoom = 1.02 + (0.08 * progress)
            x_bias = progress - 0.5
        elif motion_style == "dramatic_push":
            zoom = 1.03 + (0.16 * (progress ** 0.75))
            x_bias = 0.0
            y_bias = -0.12 * progress
        elif motion_style == "crowd_shake":
            zoom = 1.08 + (0.03 * pulse)
            x_bias = 0.0
            shake_x = np.sin(t * 34.0) * 9.0
            shake_y = np.cos(t * 29.0) * 6.0
        elif motion_style == "rivalry_faceoff_push":
            zoom = 1.04 + (0.12 * progress)
            x_bias = np.sin((progress - 0.5) * np.pi) * 0.28
        elif motion_style == "penalty_pressure_zoom":
            zoom = 1.02 + (0.18 * (progress ** 1.35))
            x_bias = 0.0
            y_bias = 0.08 * progress
        elif motion_style == "trophy_reveal":
            zoom = 1.14 - (0.09 * progress)
            x_bias = 0.0
            y_bias = -0.18 + (0.22 * progress)
            flash = 1.0 + (0.10 * pulse)
        elif motion_style == "stadium_flash":
            zoom = 1.05 + (0.06 * progress)
            x_bias = np.sin(progress * np.pi * 2.0) * 0.18
            flash = 1.0 + (0.18 if 0.18 < progress < 0.28 or 0.62 < progress < 0.72 else 0.0)
        else:
            zoom = 1.02 + (0.08 * progress)
            x_bias = 0.0

        scaled_size = (
            max(target_size[0], int(target_size[0] * zoom)),
            max(target_size[1], int(target_size[1] * zoom)),
        )
        frame = base.resize(scaled_size, Image.Resampling.LANCZOS)
        max_x = scaled_size[0] - target_size[0]
        max_y = scaled_size[1] - target_size[1]
        left = int((max_x / 2) + (x_bias * max_x * 0.45) + shake_x)
        top = int(max_y * (0.35 + (0.15 * progress) + y_bias) + shake_y)
        left = max(0, min(max_x, left))
        top = max(0, min(max_y, top))
        cropped = np.array(frame.crop((left, top, left + target_size[0], top + target_size[1]))).astype(np.float32)
        if flash != 1.0:
            cropped = np.clip(cropped * flash, 0, 255)
        return cropped.astype(np.uint8)

    clip = VideoClip(make_frame, duration=float(duration))
    try:
        clip.write_videofile(
            str(output_path),
            fps=15,
            codec="libx264",
            audio=False,
            preset="ultrafast",
            threads=2,
            logger=None,
            ffmpeg_params=["-pix_fmt", "yuv420p", "-movflags", "+faststart"],
        )
    finally:
        clip.close()
        base.close()

    if not output_path.exists() or output_path.stat().st_size < 1000:
        raise RuntimeError("Motion preview render did not produce a valid MP4.")
    return output_path


@router.post("/sports/motion-preview")
async def create_sports_motion_preview(
    request: SportsMotionPreviewRequest,
    current_user: User = Depends(require_full_access_user),
    db: AsyncSession = Depends(get_db),
):
    image_bytes = await _load_motion_preview_image_bytes(request.image_url)
    run_id = f"sports-motion-{uuid.uuid4().hex[:12]}"
    run_dir = generated_root() / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    try:
        output_path = await asyncio.to_thread(
            _render_local_motion_preview,
            image_bytes=image_bytes,
            run_dir=run_dir,
            scene_index=request.scene_index,
            duration=request.duration,
            motion_style=request.motion_style,
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Local sports motion preview failed")
        raise HTTPException(status_code=500, detail=f"Local motion preview failed: {exc}") from exc

    relative_path = relative_generated_path(output_path)
    generation = Generation(
        user_id=current_user.id,
        input_type="video",
        input_content=f"sports-motion-preview:scene-{request.scene_index + 1}",
        status="success",
        video_run_id=run_id,
        video_file=relative_path,
        video_duration_seconds=request.duration,
        video_plan_json=json.dumps({
            "source": "sports_clip_lab_motion_preview",
            "scene_index": request.scene_index,
            "motion_style": request.motion_style,
            "local_dev_first": True,
            "paid_credits_used": 0,
            "manual_approval_required": True,
        }),
        video_scenes_json=json.dumps([{
            "scene_index": request.scene_index,
            "duration": request.duration,
            "caption": request.caption,
            "motion_style": request.motion_style,
            "source": "local_image_motion_preview",
        }]),
        runway_credits_used=0,
        elevenlabs_credits_used=0,
        total_cost_usd=0,
        topic="Sports Clip Lab local motion preview",
    )
    db.add(generation)
    await db.commit()
    await db.refresh(generation)

    return {
        "generation_id": generation.id,
        "scene_index": request.scene_index,
        "duration": request.duration,
        "motion_style": request.motion_style,
        "video_file": relative_path,
        "preview_url": f"/api/generate/video/download/{quote(str(relative_path), safe='/')}",
        "download_url": f"/api/generate/video/download/{quote(str(relative_path), safe='/')}",
        "provider": "local_ffmpeg_moviepy",
        "costs": {
            "runway_credits_used": 0,
            "elevenlabs_credits_used": 0,
            "total_cost_usd": 0,
        },
        "approval_required": True,
    }


def _safe_generated_video_path(filename: str) -> Path:
    value = (filename or "").strip()
    if not value.lower().endswith(".mp4") or ".." in value or "\\" in value:
        raise HTTPException(status_code=400, detail="Invalid approved clip path.")
    root = generated_root().resolve()
    try:
        resolved = (root / value).resolve()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid approved clip path.") from exc
    if root not in resolved.parents:
        raise HTTPException(status_code=400, detail="Invalid approved clip path.")
    if not resolved.exists() or not resolved.is_file():
        raise HTTPException(status_code=404, detail="Approved local clip not found.")
    return resolved


async def _verified_user_video_path(db: AsyncSession, current_user: User, filename: str) -> Path:
    path = _safe_generated_video_path(filename)
    row = await db.execute(
        select(Generation).where(
            and_(
                Generation.user_id == current_user.id,
                Generation.input_type == "video",
                Generation.video_file == filename,
                Generation.status.in_(["success", "completed"]),
            )
        )
    )
    if not row.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Approved local clip is not available for this user.")
    return path


async def _save_uploaded_scene_clips(
    *,
    run_dir: Path,
    external_files: Optional[list[UploadFile]],
    external_scene_numbers_json: str,
) -> dict[int, Path]:
    try:
        scene_numbers = json.loads(external_scene_numbers_json or "[]")
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid uploaded scene mapping.") from exc
    if not isinstance(scene_numbers, list):
        raise HTTPException(status_code=400, detail="Invalid uploaded scene mapping.")

    files = external_files or []
    if len(files) != len(scene_numbers):
        raise HTTPException(status_code=400, detail="Uploaded clip count does not match scene mapping.")

    uploads_dir = run_dir / "uploads"
    uploads_dir.mkdir(parents=True, exist_ok=True)
    saved: dict[int, Path] = {}
    for raw_scene_number, upload in zip(scene_numbers, files):
        try:
            scene_number = int(raw_scene_number)
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Invalid uploaded scene number.") from exc
        suffix = Path(upload.filename or "").suffix.lower()
        if suffix not in {".mp4", ".mov", ".webm"}:
            raise HTTPException(status_code=400, detail="Uploaded clips must be MP4, MOV, or WebM.")
        target = uploads_dir / f"scene{scene_number}_external{suffix}"
        data = await upload.read()
        if len(data) > 200 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="Uploaded clip is too large for local stitch.")
        target.write_bytes(data)
        saved[scene_number] = target
    return saved


def _render_caption_overlay(text: str, duration: float, target_size: tuple[int, int]):
    from PIL import Image, ImageDraw, ImageFont
    import numpy as np
    from moviepy.editor import ImageClip

    width, height = target_size
    overlay = Image.new("RGBA", target_size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    try:
        font = ImageFont.truetype("DejaVuSans-Bold.ttf", 58)
    except Exception:
        font = ImageFont.load_default()

    words = str(text or "").split()
    lines: list[str] = []
    current = ""
    for word in words:
        candidate = f"{current} {word}".strip()
        bbox = draw.textbbox((0, 0), candidate, font=font)
        if bbox[2] - bbox[0] <= width - 180:
            current = candidate
        else:
            if current:
                lines.append(current)
            current = word
    if current:
        lines.append(current)
    lines = lines[:3] or [""]

    line_height = 72
    box_height = 64 + (len(lines) * line_height)
    box_top = height - box_height - 170
    box_left = 70
    box_right = width - 70
    box_bottom = box_top + box_height
    draw.rounded_rectangle((box_left, box_top, box_right, box_bottom), radius=28, fill=(0, 0, 0, 178))

    y = box_top + 34
    for line in lines:
        bbox = draw.textbbox((0, 0), line, font=font)
        x = int((width - (bbox[2] - bbox[0])) / 2)
        draw.text((x + 3, y + 3), line, font=font, fill=(0, 0, 0, 210))
        draw.text((x, y), line, font=font, fill=(255, 255, 255, 255))
        y += line_height

    return ImageClip(np.array(overlay)).set_duration(duration)


def _resize_vertical_clip(clip, target_size: tuple[int, int]):
    target_w, target_h = target_size
    scale = max(target_w / clip.w, target_h / clip.h)
    resized = clip.resize(scale)
    return resized.crop(
        x_center=resized.w / 2,
        y_center=resized.h / 2,
        width=target_w,
        height=target_h,
    )


def _render_sports_final_stitch(
    *,
    scenes: list[dict[str, Any]],
    clip_paths: dict[int, Path],
    output_path: Path,
    metadata_path: Path,
    metadata: dict[str, Any],
    voiceover_text: str,
) -> None:
    import numpy as np
    from moviepy.audio.AudioClip import AudioClip
    from moviepy.editor import CompositeVideoClip, VideoFileClip, concatenate_videoclips

    target_size = (1080, 1920)
    source_clips = []
    rendered_clips = []
    audio = None
    final = None
    try:
        for scene in scenes:
            scene_number = int(scene["scene_number"])
            source_clip = VideoFileClip(str(clip_paths[scene_number]))
            source_clips.append(source_clip)
            planned_duration = max(1.0, float(scene.get("duration") or source_clip.duration or 3))
            duration = min(planned_duration, float(source_clip.duration or planned_duration))
            resized = _resize_vertical_clip(source_clip.subclip(0, duration), target_size)
            caption = _render_caption_overlay(scene.get("caption", ""), duration, target_size)
            composed = CompositeVideoClip([resized, caption], size=target_size).set_duration(duration)
            rendered_clips.append(composed)

        final = concatenate_videoclips(rendered_clips, method="compose")
        total_duration = float(final.duration or sum(float(scene.get("duration") or 0) for scene in scenes))

        def make_music(t):
            return (
                0.025 * np.sin(2 * np.pi * 110 * t)
                + 0.018 * np.sin(2 * np.pi * 220 * t)
                + 0.012 * np.sin(2 * np.pi * 330 * t)
            )

        audio = AudioClip(make_music, duration=total_duration, fps=44100)
        final = final.set_audio(audio)
        final.write_videofile(
            str(output_path),
            fps=24,
            codec="libx264",
            audio_codec="aac",
            preset="ultrafast",
            threads=2,
            logger=None,
            ffmpeg_params=["-pix_fmt", "yuv420p", "-movflags", "+faststart"],
        )
        metadata_path.write_text(json.dumps({
            "metadata": metadata,
            "voiceover_text": voiceover_text,
            "scenes": scenes,
            "local_dev_first": True,
            "paid_credits_used": 0,
            "manual_approval_required": True,
            "auto_posted": False,
        }, indent=2), encoding="utf-8")
    finally:
        if audio:
            audio.close()
        if final:
            final.close()
        for clip in rendered_clips:
            clip.close()
        for clip in source_clips:
            clip.close()


@router.post("/sports/final-stitch")
async def create_sports_final_stitch(
    scenes_json: str = Form(...),
    metadata_json: str = Form("{}"),
    voiceover_text: str = Form(""),
    external_scene_numbers_json: str = Form("[]"),
    external_files: Optional[list[UploadFile]] = File(default=None),
    current_user: User = Depends(require_full_access_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        scenes = json.loads(scenes_json)
        metadata = json.loads(metadata_json or "{}")
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid final stitch payload.") from exc
    if not isinstance(scenes, list) or not scenes:
        raise HTTPException(status_code=400, detail="Final stitch requires approved scenes.")
    if not isinstance(metadata, dict):
        metadata = {}

    run_id = f"sports-final-{uuid.uuid4().hex[:12]}"
    run_dir = generated_root() / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    uploaded_paths = await _save_uploaded_scene_clips(
        run_dir=run_dir,
        external_files=external_files,
        external_scene_numbers_json=external_scene_numbers_json,
    )

    clip_paths: dict[int, Path] = {}
    for scene in scenes:
        if not scene.get("approved"):
            raise HTTPException(status_code=400, detail=f"Scene {scene.get('scene_number')} is not approved.")
        scene_number = int(scene.get("scene_number") or 0)
        if scene_number <= 0:
            raise HTTPException(status_code=400, detail="Invalid approved scene number.")
        source = scene.get("source")
        if source == "local_motion":
            video_file = scene.get("video_file")
            if not video_file:
                raise HTTPException(status_code=400, detail=f"Scene {scene_number} is missing a local clip file.")
            clip_paths[scene_number] = await _verified_user_video_path(db, current_user, video_file)
        elif source == "external_upload":
            if scene_number not in uploaded_paths:
                raise HTTPException(status_code=400, detail=f"Scene {scene_number} is missing its uploaded clip.")
            clip_paths[scene_number] = uploaded_paths[scene_number]
        else:
            raise HTTPException(status_code=400, detail=f"Scene {scene_number} has an unsupported clip source.")

    output_path = run_dir / "sports_clip_lab_final.mp4"
    metadata_path = run_dir / "metadata.json"
    try:
        await asyncio.to_thread(
            _render_sports_final_stitch,
            scenes=scenes,
            clip_paths=clip_paths,
            output_path=output_path,
            metadata_path=metadata_path,
            metadata=metadata,
            voiceover_text=voiceover_text,
        )
    except Exception as exc:
        logger.exception("Sports final stitch failed")
        raise HTTPException(status_code=500, detail=f"Final stitch failed: {exc}") from exc

    relative_path = relative_generated_path(output_path)
    generation = Generation(
        user_id=current_user.id,
        input_type="video",
        input_content="sports-clip-lab-final-stitch",
        status="success",
        video_run_id=run_id,
        video_file=relative_path,
        video_duration_seconds=int(sum(float(scene.get("duration") or 0) for scene in scenes)),
        video_plan_json=json.dumps({
            "source": "sports_clip_lab_final_stitch",
            "approved_scene_count": len(scenes),
            "local_dev_first": True,
            "paid_credits_used": 0,
            "manual_approval_required": True,
            "auto_posted": False,
        }),
        video_scenes_json=json.dumps(scenes),
        video_platform_meta_json=json.dumps(metadata),
        runway_credits_used=0,
        elevenlabs_credits_used=0,
        total_cost_usd=0,
        topic="Sports Clip Lab final stitch",
    )
    db.add(generation)
    await db.commit()
    await db.refresh(generation)

    render_manifest = {
        "run_id": run_id,
        "final_video": relative_path,
        "metadata_file": relative_generated_path(metadata_path),
        "approved_scene_count": len(scenes),
        "scene_sources": [
            {
                "scene_number": int(scene.get("scene_number") or 0),
                "source": scene.get("source"),
                "duration": scene.get("duration"),
                "motion_style": scene.get("motion_style"),
            }
            for scene in scenes
        ],
        "audio": {
            "voiceover_text_present": bool(voiceover_text.strip()),
            "provider": "local_silent_or_embedded_clip_audio",
        },
        "captions": {
            "source": "approved_scene_captions",
            "burned_in": True,
        },
        "costs": {
            "runway_credits_used": 0,
            "elevenlabs_credits_used": 0,
            "total_cost_usd": 0,
        },
        "auto_posted": False,
    }

    return {
        "generation_id": generation.id,
        "run_id": run_id,
        "video_file": relative_path,
        "preview_url": f"/api/generate/video/download/{quote(str(relative_path), safe='/')}",
        "download_url": f"/api/generate/video/download/{quote(str(relative_path), safe='/')}",
        "metadata_file": relative_generated_path(metadata_path),
        "render_manifest": render_manifest,
        "scene_count": len(scenes),
        "costs": {
            "runway_credits_used": 0,
            "elevenlabs_credits_used": 0,
            "total_cost_usd": 0,
        },
        "auto_posted": False,
        "approval_source": "manual_scene_clip_decisions",
    }


# Phase 2 — Runway preview path DISABLED (quarantined, not repaired).
# The Runway branch of the generate-from-preview flow charged Runway
# credits and marked generations "success" while returning no watchable
# video (a JSON list of clip URLs in video_file — no stitching, no
# audio, no captions). Any request whose approved scenes are not ALL
# stock (method == "stock") is rejected with HTTP 410 at the route, and
# the worker below fails fast with the same message if it is ever
# reached with non-stock scenes. Stock-only previews still render via
# this endpoint (that path demonstrably works — it produces a real
# MP4). AI-hero scenes render via the Shot Plan flow (Phase 2, Gate 4).
# Repair of the Runway path is a Phase 3+ decision, not part of Phase 2.
_PREVIEW_RUNWAY_DISABLED_MSG = (
    "The Runway preview render path is disabled: it charged Runway "
    "credits and returned no watchable video (no stitching, audio, or "
    "captions). Stock-only previews still render here; AI-hero scenes "
    "render via the Shot Plan flow."
)


async def generate_video_from_approved_preview(
    generation_id: int,
    preview_id: str,
    scenes: list[dict[str, Any]],
    user_id: int,
    dry_run: bool = True,
    script: Optional[str] = None,
    niche: str = "general",
    tts_provider: str = "free",
    voice_id: str = "21m00Tcm4TlvDq8ikWAM",
    confirmed_plan: Optional[dict[str, Any]] = None,
):
    """Background task: generate video from approved preview scenes.
    generation_id must reference a pre-created Generation row (status=queued).
    Progress is written to _task_progress[generation_id] throughout."""
    env_dry_run = os.getenv("VIDEO_GENERATION_DRY_RUN", "1") == "1"
    effective_dry_run = dry_run or env_dry_run  # either flag = no spend
    user_email = None
    diagnostic_reason = _preview_render_reason(
        request_dry_run=bool(dry_run),
        env_dry_run=env_dry_run,
        render_enabled=server_video_rendering_enabled(),
    )

    # Durable progress (Gate 4): _upd writes the in-memory entry AND the
    # Generation row's progress_json / current_stage, so progress survives
    # a restart and GET /api/jobs/{id} (and /video/progress/{id}) can read
    # it from the DB instead of the in-memory dict. The row is attached to
    # _progress_row once loaded; before that (and when it is missing) only
    # the in-memory entry is written. A failed DB commit never breaks the
    # render — the in-memory entry is still updated and the next commit
    # persists the progress.
    _progress_row: dict[str, object] = {"session": None, "generation": None}

    async def _upd(percent: int, message: str, step: str = ""):
        entry = {
            "percent": percent,
            "message": message,
            "step": step,
            "reason": diagnostic_reason,
            "updated_at": datetime.utcnow().isoformat(),
        }
        _task_progress[generation_id] = entry
        generation_obj = _progress_row.get("generation")
        session_obj = _progress_row.get("session")
        if generation_obj is not None and session_obj is not None:
            try:
                generation_obj.progress_json = json.dumps(entry)
                generation_obj.current_stage = step or None
                await session_obj.commit()
            except Exception:
                pass

    await _upd(5, "Starting...", "init")

    async with AsyncSessionLocal() as session:
        row = await session.execute(select(Generation).where(Generation.id == generation_id))
        generation = row.scalar_one_or_none()
        if not generation:
            logger.error(f"[VideoGen] generation_id={generation_id} not found in DB")
            await _upd(0, "Internal error: generation record missing", "error")
            return
        _progress_row["session"] = session
        _progress_row["generation"] = generation
        user_row = await session.execute(select(User).where(User.id == user_id))
        user = user_row.scalar_one_or_none()
        user_email = getattr(user, "email", None)
        _log_preview_render_diag(
            event="worker_start",
            user_email=user_email,
            generation_id=generation_id,
            dry_run=bool(dry_run),
            env_dry_run=env_dry_run,
            effective_dry_run=effective_dry_run,
            tts_provider=tts_provider,
            failure_reason=diagnostic_reason,
        )

        generation.status = "processing"
        generation.video_plan_json = json.dumps({
            "preview_id": preview_id,
            "scenes": scenes,
            "dry_run": effective_dry_run,
            "dry_run_request": bool(dry_run),
            "env_dry_run": env_dry_run,
            "diagnostic_reason": diagnostic_reason,
            "script": script,
            "confirmed_plan": confirmed_plan,
        })
        await session.commit()

        if effective_dry_run:
            await _upd(100, "Dry run only - no MP4 rendered.", "done")
            generation.status = "success"
            generation.video_scenes_json = json.dumps(scenes)
            generation.video_duration_seconds = int(sum(float(s.get("duration", 5) or 5) for s in scenes)) if scenes else None
            generation.error_message = diagnostic_reason
            # Gate 5: a dry-run spends $0, and the ledger says so —
            # planned is the preview's estimate, actual is 0.
            # Gate 6: the dry-run ledger bills planned TTS chars — count
            # the words that would actually be spoken, not the [HOOK] /
            # [BODY] / [CTA] structure markers.
            dry_run_script = strip_script_labels(
                (script or "").strip()
                or " ".join(
                    str(s.get("subtitle") or s.get("source_text") or "").strip()
                    for s in scenes
                ).strip()
            )
            dry_run_planned_credits = round(
                sum(float(s.get("credits_cost", 0) or 0) for s in scenes), 2
            )
            dry_run_planned_chars = elevenlabs_chars_for(
                text=dry_run_script, requested_provider=tts_provider
            )
            await record_costs(
                session,
                generation=generation,
                provider="runway",
                resource=f"runway video generation ({len(scenes)} scenes)",
                credits_planned=dry_run_planned_credits,
                cost_usd_planned=runway_cost_usd(dry_run_planned_credits),
                credits_actual=0.0,
                cost_usd_actual=0.0,
            )
            await record_costs(
                session,
                generation=generation,
                provider="elevenlabs",
                resource=f"elevenlabs tts ({dry_run_planned_chars} chars)",
                credits_planned=dry_run_planned_chars,
                cost_usd_planned=elevenlabs_cost_usd(dry_run_planned_chars),
                credits_actual=0,
                cost_usd_actual=0.0,
            )
            await session.commit()
            _log_preview_render_diag(
                event="dry_run_complete",
                user_email=user_email,
                generation_id=generation_id,
                dry_run=bool(dry_run),
                env_dry_run=env_dry_run,
                effective_dry_run=effective_dry_run,
                tts_provider=tts_provider,
                failure_reason=diagnostic_reason,
            )
            return

        all_stock_mode = bool(scenes) and all(str(scene.get("method", "")).lower() == "stock" for scene in scenes)
        if all_stock_mode:
            try:
                await _upd(20, "Footage mode detected — building stock clips...", "stock")
                run_id = new_run_id()

                # Gate 6: strip [HOOK]/[BODY]/[CTA] labels BEFORE TTS and
                # BEFORE captioning. script_text feeds the voiceover, the
                # beat segmentation, the per-scene captions, the SEO
                # metadata and the billing char counts below — one strip
                # here covers all of them. (/video/free already builds
                # its text from parsed parts, so it needs no change.)
                script_text = strip_script_labels(
                    (script or "").strip()
                    or " ".join(
                        str(scene.get("subtitle") or scene.get("source_text") or "").strip()
                        for scene in scenes
                    ).strip()
                )

                audio_path = None
                audio_warning = None
                tts_result = None  # Gate 5: the actual TTS provider (for honest billing)
                if script_text:
                    if effective_dry_run:
                        await _upd(28, "Dry-run: skipping TTS.", "tts")
                    else:
                        try:
                            tts_result = generate_voice(
                                VoiceGenRequest(
                                    text=script_text,
                                    voice_id=voice_id,
                                    force_free=(tts_provider == "free"),
                                    allow_silent=is_silent_fallback_enabled(tts_provider),
                                )
                            )
                            audio_path = tts_result.audio_file
                            if getattr(tts_result, "provider", "") == "silent":
                                audio_warning = getattr(tts_result, "warning", None) or "Audio was not generated; explicit silent fallback was used."
                                await _upd(35, "Silent fallback selected - no audio track generated.", "tts")
                            else:
                                # #163: name the provider that ACTUALLY
                                # delivered the audio so a gTTS fallback
                                # render is never mistaken for Edge.
                                _tts_used = getattr(tts_result, "provider", None) or "unknown"
                                await _upd(35, f"Voice track generated (provider: {_tts_used}).", "tts")
                        except Exception as tts_exc:
                            logger.warning(f"[VideoGen] Stock-mode TTS failed, continuing silent: {tts_exc}")
                            audio_warning = f"Audio was not generated; TTS failed: {str(tts_exc)[:160]}"

                if (
                    not effective_dry_run
                    and is_audio_required_enabled()
                    and not _is_valid_audio_file(audio_path)
                    and not is_silent_fallback_enabled(tts_provider)
                ):
                    generation.status = "failed"
                    generation.error_message = (
                        "Voice generation failed, so rendering was stopped to avoid silent output and unnecessary cost. "
                        "Retry with Free TTS or fix ElevenLabs settings."
                    )
                    await session.commit()
                    await _upd(0, generation.error_message, "error")
                    return

                source_durations = [float(_normalize_scene_duration(scene.get("duration", 5), default=5)) for scene in scenes]
                audio_duration = _get_audio_duration_seconds(audio_path) if not effective_dry_run else None
                if audio_duration and audio_duration > 0:
                    balanced_durations = _rebalance_scene_durations(source_durations, target_total=audio_duration)
                else:
                    balanced_durations = source_durations

                # Dynamic scene count (segmentation-first): prefer 1 beat per scene.
                # This is internal only: no schema/API changes.
                beats = _segment_script_into_beats(script_text)
                max_scenes = 6
                allocated_scene_count = min(max_scenes, len(beats)) if beats else len(scenes)
                merged_beats = max(0, (len(beats) - allocated_scene_count)) if beats else 0
                print(
                    "[SCENE_ALLOCATION] "
                    f"total_beats={len(beats)} scene_count={allocated_scene_count} merged_beats={merged_beats}"
                )

                # Build durations for the allocated scene count (keep deterministic; match total audio when available).
                if audio_duration and audio_duration > 0:
                    # Use equal durations that sum to the audio duration (avoid ratio caps that can create a huge last scene).
                    per = max(2.0, float(audio_duration) / float(max(1, allocated_scene_count)))
                    alloc_durations = [per] * allocated_scene_count
                    drift = float(audio_duration) - sum(alloc_durations)
                    alloc_durations[-1] = max(2.0, alloc_durations[-1] + drift)
                else:
                    total = float(sum(balanced_durations) or (allocated_scene_count * 5.0))
                    per = total / float(max(1, allocated_scene_count))
                    alloc_durations = [per] * allocated_scene_count

                scripted_scene_captions = _split_script_for_scenes(
                    script_text=script_text,
                    scene_count=allocated_scene_count,
                    durations=alloc_durations,
                )

                hook_source_scene = next((s for s in scenes if str(s.get("scene_type") or "").lower() == "hook"), scenes[0] if scenes else {})
                body_source_scenes = [
                    s for s in scenes
                    if str(s.get("scene_type") or "").lower() not in {"hook", "cta"}
                ]
                cta_source_scene = next((s for s in reversed(scenes) if str(s.get("scene_type") or "").lower() == "cta"), scenes[-1] if scenes else {})

                start_sec = 0.0
                scene_rows = []
                body_source_index = 0
                scene_count_changed = allocated_scene_count != len(scenes)
                for idx in range(1, len(scripted_scene_captions) + 1):
                    part = "hook" if idx == 1 else ("cta" if idx == len(scripted_scene_captions) else "body")
                    if part == "hook":
                        scene = hook_source_scene or {}
                    elif part == "cta":
                        scene = cta_source_scene or {}
                    else:
                        if body_source_scenes:
                            scene = body_source_scenes[min(body_source_index, len(body_source_scenes) - 1)]
                        else:
                            scene = hook_source_scene or cta_source_scene or {}
                        body_source_index += 1
                    duration = float(alloc_durations[idx - 1] if idx - 1 < len(alloc_durations) else 5.0)
                    end_sec = start_sec + duration
                    # Spoken/caption truth: store in subtitle/source_text (never in on_screen_text).
                    # Display-only on_screen_text may differ later (hook treatment), but in preview
                    # workflow we default it to the spoken line for safety.
                    spoken_text = str(
                        scripted_scene_captions[idx - 1]
                        or scene.get("subtitle")
                        or scene.get("source_text")
                        or ""
                    ).strip()
                    display_text = str(scene.get("on_screen_text") or spoken_text).strip()
                    visual_description = str(scene.get("description") or "Stock footage scene").strip()
                    # If we expanded preview scenes into more spoken beats, generic preview descriptions
                    # become misleading for body scenes. Use the spoken beat itself as the stock seed.
                    if scene_count_changed and part == "body":
                        visual_description = spoken_text or visual_description
                    scene_rows.append(
                        {
                            "scene": idx,
                            "start": start_sec,
                            "end": end_sec,
                            "part": part,
                            "source_text": spoken_text,
                            "subtitle": spoken_text,
                            "visual_description": visual_description,
                            "on_screen_text": display_text,
                            "energy": "curiosity",
                        }
                    )
                    _log_scene_text_check(
                        scene_idx=idx,
                        subtitle=spoken_text,
                        on_screen_text=display_text,
                        visual_description=visual_description,
                    )
                    start_sec = end_sec

                stock_scenes = scenes_from_rows(scene_rows)
                if not stock_scenes:
                    raise RuntimeError("Failed to build stock timeline from approved scenes")

                stock_scenes = await run_with_render_timeout(
                    fetch_scene_clips(
                        stock_scenes,
                        run_id=run_id,
                        mode="stock",
                        available_credits=0.0,
                    )
                )
                await _upd(75, "Assembling footage video...", "render")
                render_result = await run_with_render_timeout(
                    asyncio.to_thread(assemble_video, stock_scenes, run_id=run_id, audio_path=audio_path)
                )
                rendered_path = render_result.get("video_path")
                rendered_exists = bool(rendered_path and Path(rendered_path).exists())
                _log_preview_render_diag(
                    event="render_end",
                    user_email=user_email,
                    generation_id=generation_id,
                    dry_run=bool(dry_run),
                    env_dry_run=env_dry_run,
                    effective_dry_run=effective_dry_run,
                    tts_provider=tts_provider,
                    final_mp4_path=rendered_path,
                    failure_reason=None if rendered_exists else "Render completed but final MP4 path was missing.",
                )
                if not rendered_exists:
                    raise RuntimeError("Render completed but final MP4 file was not found.")

                seo_metadata = None
                if script_text:
                    try:
                        seo_metadata = await generate_youtube_metadata(
                            script=script_text,
                            niche=niche or "general",
                            duration=int(sum(float(s.get("duration", 5) or 5) for s in scenes)),
                        )
                    except Exception as seo_exc:
                        logger.warning(f"[VideoGen] SEO metadata failed in stock mode: {seo_exc}")

                video_path_obj = Path(render_result["video_path"])
                thumb_path = render_result.get("thumbnail_path")

                raw_thumb_text = (
                    (seo_metadata or {}).get("thumbnail_text")
                    or (seo_metadata or {}).get("title")
                    or ""
                )
                title_for_thumb = _prepare_thumbnail_text(raw_thumb_text, script_text=script_text)
                if title_for_thumb:
                    try:
                        thumb_path = render_thumbnail(str(video_path_obj), title_for_thumb, thumb_path)
                    except Exception as thumb_exc:
                        logger.warning(f"[VideoGen] Thumbnail overlay failed in stock mode: {thumb_exc}")

                stored_video_file, stored_thumb_file = _organize_run_assets(
                    run_id=run_id,
                    video_path=video_path_obj,
                    thumbnail_path=thumb_path,
                    title=(seo_metadata or {}).get("title"),
                )

                platform_meta = None
                if isinstance(confirmed_plan, dict):
                    maybe_meta = confirmed_plan.get("platform_meta")
                    if isinstance(maybe_meta, dict):
                        platform_meta = maybe_meta

                generation.status = "success"
                generation.video_run_id = run_id
                generation.video_file = stored_video_file
                generation.video_thumbnail = stored_thumb_file
                generation.video_duration_seconds = int(sum(float(s.get("duration", 5) or 5) for s in scenes))
                generation.video_scenes_json = json.dumps(scenes)
                # Gate 5 — cost integrity (all spend through record_costs()):
                # stock footage burns 0 Runway credits; ElevenLabs bills
                # ONLY when the voice that was actually delivered came
                # from ElevenLabs. The old line billed len(script_text)
                # whenever the REQUESTED provider was not "free" — so an
                # ElevenLabs attempt that fell back to Edge TTS still
                # billed full ElevenLabs chars.
                stock_el_planned = elevenlabs_chars_for(
                    text=script_text, requested_provider=tts_provider
                )
                stock_el_actual = elevenlabs_chars_for(
                    text=script_text,
                    requested_provider=tts_provider,
                    actual_provider=getattr(tts_result, "provider", None)
                    if tts_result is not None
                    else None,
                    dry_run=effective_dry_run,
                )
                generation.runway_credits_used = 0.0
                generation.elevenlabs_credits_used = stock_el_actual
                generation.total_cost_usd = elevenlabs_cost_usd(stock_el_actual)
                await record_costs(
                    session,
                    generation=generation,
                    provider="runway",
                    resource=f"runway video generation ({len(scenes)} scenes, stock)",
                    credits_planned=0.0,
                    cost_usd_planned=0.0,
                    credits_actual=0.0,
                    cost_usd_actual=0.0,
                )
                await record_costs(
                    session,
                    generation=generation,
                    provider="elevenlabs",
                    resource=f"elevenlabs tts ({stock_el_planned} chars)",
                    credits_planned=stock_el_planned,
                    cost_usd_planned=elevenlabs_cost_usd(stock_el_planned),
                    credits_actual=stock_el_actual,
                    cost_usd_actual=elevenlabs_cost_usd(stock_el_actual),
                )
                generation.video_platform_meta_json = json.dumps(platform_meta) if platform_meta else None
                generation.seo_title = (seo_metadata or {}).get("title") if isinstance(seo_metadata, dict) else None
                generation.seo_description = (seo_metadata or {}).get("description") if isinstance(seo_metadata, dict) else None
                generation.seo_tags = json.dumps((seo_metadata or {}).get("tags", [])) if isinstance(seo_metadata, dict) else None
                generation.seo_hashtags = json.dumps((seo_metadata or {}).get("hashtags", [])) if isinstance(seo_metadata, dict) else None
                generation.thumbnail_text = (seo_metadata or {}).get("thumbnail_text") if isinstance(seo_metadata, dict) else None
                generation.error_message = audio_warning
                await session.commit()
                await _upd(100, "Footage video complete.", "done")
                _log_preview_render_diag(
                    event="persist_success",
                    user_email=user_email,
                    generation_id=generation_id,
                    dry_run=bool(dry_run),
                    env_dry_run=env_dry_run,
                    effective_dry_run=effective_dry_run,
                    tts_provider=tts_provider,
                    final_mp4_path=str(generated_root() / stored_video_file),
                )
                _task_progress.pop(generation_id, None)
                return
            except Exception as exc:
                logger.error(f"[VideoGen] stock generation_id={generation_id} failed: {exc}", exc_info=True)
                _log_preview_render_diag(
                    event="render_failed",
                    user_email=user_email,
                    generation_id=generation_id,
                    dry_run=bool(dry_run),
                    env_dry_run=env_dry_run,
                    effective_dry_run=effective_dry_run,
                    tts_provider=tts_provider,
                    failure_reason=str(exc)[:180],
                )
                await _upd(0, f"Failed: {str(exc)[:120]}", "error")
                try:
                    generation.status = "failed"
                    generation.error_message = str(exc)[:500]
                    await session.commit()
                except Exception:
                    async with AsyncSessionLocal() as recovery:
                        from sqlalchemy import update as sa_update
                        await recovery.execute(
                            sa_update(Generation)
                            .where(Generation.id == generation_id)
                            .values(status="failed", error_message=str(exc)[:500])
                        )
                        await recovery.commit()
                return

        # Phase 2 guard: the Runway branch below is unreachable by design
        # (the route rejects non-stock scenes with 410 before queueing).
        # Fail fast here too, so no future caller can reach Runway
        # through this worker and spend credits on a path that returns
        # no watchable video. The block below is kept for the Phase 3+
        # repair — it is not deleted, just unreachable while this
        # guard stands.
        generation.status = "failed"
        generation.error_message = _PREVIEW_RUNWAY_DISABLED_MSG
        await session.commit()
        await _upd(0, _PREVIEW_RUNWAY_DISABLED_MSG, "error")
        return

        try:
            runway = RunwayMLClient()

            await _upd(15, "Submitting scene 1 to RunwayML...", "runway")

            # ── Scene 0: image → video ────────────────────────────────────────
            task_ids = []
            clips = []
            credits_used = 0.0

            first = scenes[0]
            first_img = _image_from_data_url(first["image_url"])
            first_video = await runway.image_to_video(
                image=first_img,
                prompt=first.get("description", "presenter speaking"),
                duration=_normalize_scene_duration(first.get("duration", 5), default=5),
                model="gen4.5",
            )
            clips.append(first_video["video_url"])
            task_ids.append(first_video["task_id"])
            credits_used += float(first_video["credits_used"])

            # ── Scenes 1+: extend from previous OR independent image→video ────
            total_scenes = len(scenes)
            for idx, scene in enumerate(scenes[1:], start=1):
                pct = 15 + int((idx / total_scenes) * 55)
                await _upd(pct, f"Rendering scene {idx + 1} of {total_scenes}...", "runway")

                img_url = scene.get("image_url")
                method = scene.get("method", "generate")
                if method == "extend":
                    clip = await runway.extend_video(
                        previous_video_url=clips[-1],
                        prompt=scene.get("description", "continue motion"),
                        duration=_normalize_scene_duration(scene.get("duration", 5), default=5),
                        model="gen4.5",
                    )
                elif img_url:
                    clip = await runway.image_to_video(
                        image=_image_from_data_url(img_url),
                        prompt=scene.get("description", "presenter speaking"),
                        duration=_normalize_scene_duration(scene.get("duration", 5), default=5),
                        model="gen4.5",
                    )
                else:
                    clip = await runway.extend_video(
                        previous_video_url=clips[-1],
                        prompt=scene.get("description", "continue motion"),
                        duration=_normalize_scene_duration(scene.get("duration", 5), default=5),
                        model="gen4.5",
                    )
                clips.append(clip["video_url"])
                task_ids.append(clip.get("task_id", ""))
                credits_used += float(clip["credits_used"])

            # ── Persist results ───────────────────────────────────────────────
            await _upd(95, "Saving results...", "saving")
            generation.status = "success"
            generation.video_run_id = task_ids[0] if task_ids else None
            generation.video_file = json.dumps(clips)
            generation.video_scenes_json = json.dumps(scenes)
            # Gate 5 — cost integrity: planned is the approved preview's
            # estimate (scene credits_cost); actual is what Runway
            # really charged (client-reported credits). The old code
            # recorded only the actual and lost the estimate. No TTS
            # runs on this path, so no ElevenLabs row is recorded.
            runway_planned = round(
                sum(float(s.get("credits_cost", 0) or 0) for s in scenes), 2
            )
            generation.runway_credits_used = round(credits_used, 2)
            generation.total_cost_usd = runway_cost_usd(credits_used)
            generation.error_message = None
            await record_costs(
                session,
                generation=generation,
                provider="runway",
                resource=f"runway video generation ({len(scenes)} scenes, gen4.5)",
                credits_planned=runway_planned,
                cost_usd_planned=runway_cost_usd(runway_planned),
                credits_actual=credits_used,
                cost_usd_actual=runway_cost_usd(credits_used),
            )
            await session.commit()
            await _upd(100, "Video generation complete!", "done")
            _task_progress.pop(generation_id, None)  # clean up on success
        except Exception as exc:
            logger.error(f"[VideoGen] generation_id={generation_id} failed: {exc}", exc_info=True)
            await _upd(0, f"Failed: {str(exc)[:120]}", "error")
            try:
                generation.status = "failed"
                generation.error_message = str(exc)[:500]
                await session.commit()
            except Exception:
                async with AsyncSessionLocal() as recovery:
                    from sqlalchemy import update as sa_update
                    await recovery.execute(
                        sa_update(Generation)
                        .where(Generation.id == generation_id)
                        .values(status="failed", error_message=str(exc)[:500])
                    )
                    await recovery.commit()


@router.post("/video/generate-from-preview")
async def generate_video_from_preview(
    request: GenerateFromPreviewRequest,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(require_video_render_access),
    db: AsyncSession = Depends(get_db),
):
    # Phase 2: Runway preview path DISABLED (see
    # _PREVIEW_RUNWAY_DISABLED_MSG). Mirror the worker's own branching
    # exactly: a scene counts as stock only when method == "stock";
    # anything else (including a missing method) would take the Runway
    # branch, so it is rejected here — before any DB row, log line, or
    # spend. Stock-only requests pass through unchanged.
    if any(
        str(scene.get("method", "")).lower() != "stock"
        for scene in (request.approved_scenes or [])
    ):
        raise HTTPException(status_code=410, detail=_PREVIEW_RUNWAY_DISABLED_MSG)

    env_dry_run = is_video_dry_run_enabled()
    effective_dry_run = bool(request.dry_run or env_dry_run)
    diagnostic_reason = _preview_render_reason(
        request_dry_run=bool(request.dry_run),
        env_dry_run=env_dry_run,
        render_enabled=server_video_rendering_enabled(),
    )
    _log_preview_render_diag(
        event="queued_request",
        user_email=getattr(current_user, "email", None),
        generation_id=None,
        dry_run=bool(request.dry_run),
        env_dry_run=env_dry_run,
        effective_dry_run=effective_dry_run,
        tts_provider=request.tts_provider,
        failure_reason=diagnostic_reason,
    )
    if not request.approved_scenes:
        raise HTTPException(status_code=400, detail="No approved scenes provided")
    assert_video_duration_allowed(
        sum(float(scene.get("duration", 0) or 0) for scene in request.approved_scenes)
    )

    if not request.dry_run:
        preview_script = (request.full_script or request.script or "").strip()
        if not preview_script:
            preview_script = " ".join(
                str(
                    scene.get("caption_text")
                    or scene.get("on_screen_text")
                    or scene.get("subtitle")
                    or scene.get("description")
                    or ""
                ).strip()
                for scene in request.approved_scenes
            ).strip()
        quality_issue = _script_quality_issue(preview_script)
        if quality_issue:
            raise HTTPException(status_code=400, detail=quality_issue)

    # Pre-create the Generation row so we can return its ID immediately for polling.
    generation = Generation(
        user_id=current_user.id,
        input_type="video",
        input_content=f"preview:{request.preview_id}"[:5000],
        status="queued",
    )
    db.add(generation)
    await db.commit()
    await db.refresh(generation)
    generation_id = generation.id

    # Seed the progress tracker so the polling endpoint can respond instantly.
    # Gate 4: the seed is persisted on the row too (percent 0 — no work has
    # been done yet; a queued job must never report a made-up percentage).
    _task_progress[generation_id] = {
        "percent": 0,
        "message": "Queued for dry-run metadata validation..." if effective_dry_run else "Queued for real free-footage render...",
        "step": "queued",
        "reason": diagnostic_reason,
        "updated_at": datetime.utcnow().isoformat(),
    }
    generation.progress_json = json.dumps(_task_progress[generation_id])
    generation.current_stage = "queued"
    await db.commit()
    _log_preview_render_diag(
        event="queued_created",
        user_email=getattr(current_user, "email", None),
        generation_id=generation_id,
        dry_run=bool(request.dry_run),
        env_dry_run=env_dry_run,
        effective_dry_run=effective_dry_run,
        tts_provider=request.tts_provider,
        failure_reason=diagnostic_reason,
    )

    render_token = await acquire_render_slot()
    background_tasks.add_task(
        _generate_video_from_preview_with_slot,
        render_token,
        generation_id=generation_id,
        preview_id=request.preview_id,
        scenes=request.approved_scenes,
        user_id=current_user.id,
        dry_run=request.dry_run,
        script=request.script,
        niche=request.niche,
        tts_provider=request.tts_provider,
        voice_id=request.voice_id,
        confirmed_plan=request.confirmed_plan,
    )

    return {
        "status": "queued",
        "generation_id": generation_id,
        "preview_id": request.preview_id,
        "message": "Video generation started in background.",
        "dry_run": request.dry_run,
        "effective_dry_run": effective_dry_run,
        "diagnostic_reason": diagnostic_reason,
    }


async def _generate_video_from_preview_with_slot(render_token: object, **kwargs):
    try:
        try:
            await run_with_render_timeout(generate_video_from_approved_preview(**kwargs))
        except TimeoutError as exc:
            generation_id = kwargs.get("generation_id")
            if generation_id:
                async with AsyncSessionLocal() as session:
                    from sqlalchemy import update as sa_update
                    # Gate 4: the timeout also persists the error progress
                    # on the row, so the DB (not just the in-memory dict)
                    # records why the job failed.
                    await session.execute(
                        sa_update(Generation)
                        .where(Generation.id == generation_id)
                        .values(
                            status="failed",
                            error_message=f"Video render exceeded timeout: {exc}"[:500],
                            progress_json=json.dumps({
                                "percent": 0,
                                "message": "Video render exceeded timeout.",
                                "step": "error",
                                "updated_at": datetime.utcnow().isoformat(),
                            }),
                            current_stage="error",
                        )
                    )
                    await session.commit()
                _task_progress[int(generation_id)] = {
                    "percent": 0,
                    "message": "Video render exceeded timeout.",
                    "step": "error",
                    "updated_at": datetime.utcnow().isoformat(),
                }
    finally:
        await release_render_slot(render_token)


@router.get("/video/progress/{generation_id}")
async def get_video_generation_progress(
    generation_id: int,
    current_user: User = Depends(require_full_access_user),
    db: AsyncSession = Depends(get_db),
):
    """Poll the progress of a background video generation task.
    Returns {generation_id, status, percent 0-100, message, step, updated_at}.
    Poll every 3-5 seconds while status is queued or processing."""
    row = await db.execute(
        select(Generation).where(
            and_(Generation.id == generation_id, Generation.user_id == current_user.id)
        )
    )
    generation = row.scalar_one_or_none()
    if not generation:
        raise HTTPException(status_code=404, detail="Generation not found")

    if generation.status == "success":
        _task_progress.pop(generation_id, None)
        metadata_only = not bool(generation.video_file)
        success_message = generation.error_message if metadata_only and generation.error_message else "Video generation complete!"
        return {
            "generation_id": generation_id,
            "status": "success",
            "percent": 100,
            "message": success_message,
            "step": "done",
            "metadata_only": metadata_only,
            "reason": generation.error_message if metadata_only else None,
            "updated_at": generation.created_at.isoformat() if generation.created_at else None,
        }

    if generation.status == "failed":
        _task_progress.pop(generation_id, None)
        return {
            "generation_id": generation_id,
            "status": "failed",
            "percent": 0,
            "message": generation.error_message or "Generation failed.",
            "step": "error",
            "updated_at": None,
        }

    # If the server restarted mid-job, in-memory progress is lost and the background task
    # will never finish. Mark stale rows as failed so the UI doesn't stay stuck forever.
    progress_entry = _task_progress.get(generation_id)
    if generation.status in {"queued", "processing"} and not progress_entry:
        try:
            created_at = generation.created_at
            if created_at:
                age_seconds = (datetime.utcnow() - created_at).total_seconds()
            else:
                age_seconds = 0
        except Exception:
            age_seconds = 0
        stale_after = int(os.getenv("VIDEO_PROGRESS_STALE_SECONDS", "300"))
        if age_seconds >= stale_after:
            generation.status = "failed"
            generation.error_message = (
                "Video generation was interrupted (server restart or worker crash). "
                "Please retry."
            )
            try:
                await db.commit()
            except Exception:
                pass
            return {
                "generation_id": generation_id,
                "status": "failed",
                "percent": 0,
                "message": generation.error_message,
                "step": "error",
                "updated_at": None,
            }

    # Durable progress (Gate 4): the DB row is the source of truth after a
    # restart, when the in-memory dict is gone. The in-memory entry wins
    # while the job is live (it is the freshest write). NEVER fabricate a
    # percentage: when no progress was ever reported, percent is null and
    # the message says so — not a made-up "Processing... 5%".
    stored_progress = None
    if generation.progress_json:
        try:
            stored_progress = json.loads(generation.progress_json)
        except Exception:
            stored_progress = None
    progress = _task_progress.get(generation_id) or stored_progress or {
        "percent": None,
        "message": "Queued — no progress reported yet.",
        "step": generation.current_stage or "queued",
        "updated_at": None,
    }
    return {"generation_id": generation_id, "status": generation.status, **progress}


@router.get("/video/characters/presets")
async def get_character_presets(current_user: User = Depends(require_full_access_user)):
    manager = CharacterManager()
    return {"presets": list(manager.preset_library.values())}


@router.post("/regenerate-thumbnail")
async def regenerate_thumbnail(
    request: RegenerateThumbnailRequest,
    current_user: User = Depends(require_full_access_user),
    db: AsyncSession = Depends(get_db),
):
    row = await db.execute(
        select(Generation).where(and_(Generation.id == request.video_id, Generation.user_id == current_user.id))
    )
    generation = row.scalar_one_or_none()
    if not generation:
        raise HTTPException(status_code=404, detail="Video generation not found")

    if not generation.video_file:
        raise HTTPException(status_code=400, detail="Video file not available")

    generated_root = Path(__file__).resolve().parents[1] / "generated_videos"
    video_path = (generated_root / generation.video_file).resolve()
    if generated_root.resolve() not in video_path.parents:
        raise HTTPException(status_code=400, detail="Invalid video path")
    if not video_path.exists():
        raise HTTPException(status_code=404, detail="Video file not found on disk")

    target_thumb = str(video_path).replace(".mp4", ".jpg")
    safe_zone = None
    if request.layout == "shorts_safe":
        from utils.thumbnail import compose_safezone_thumbnail, extract_video_frame
        from utils.thumbnail_safezone import check_thumbnail_safezone

        frame_path = extract_video_frame(str(video_path), str(video_path).replace(".mp4", "_frame.jpg"))
        thumbnail_path = compose_safezone_thumbnail(frame_path, request.thumbnail_text, target_thumb)
        safe_zone = check_thumbnail_safezone(thumbnail_path)
    else:
        thumbnail_path = render_thumbnail(str(video_path), request.thumbnail_text, target_thumb)
    generation.video_thumbnail = _relative_generated_asset_path(thumbnail_path)
    generation.thumbnail_text = request.thumbnail_text
    await db.commit()

    return {
        "safe_zone": safe_zone,
        "video_id": generation.id,
        "thumbnail_url": f"/api/generate/video/thumbnail/{quote(str(_relative_generated_asset_path(thumbnail_path) or ''), safe='/')}",
        "thumbnail_path": _relative_generated_asset_path(thumbnail_path),
    }


@router.post("/video/editor/save")
async def save_video_editor_changes(
    request: SaveVideoEditorRequest,
    current_user: User = Depends(require_full_access_user),
    db: AsyncSession = Depends(get_db),
):
    row = await db.execute(
        select(Generation).where(and_(Generation.id == request.video_id, Generation.user_id == current_user.id))
    )
    generation = row.scalar_one_or_none()
    if not generation:
        raise HTTPException(status_code=404, detail="Video generation not found")

    existing_meta = {}
    try:
        existing_meta = json.loads(generation.video_platform_meta_json) if generation.video_platform_meta_json else {}
    except Exception:
        existing_meta = {}

    editor_payload = {
        "captions": request.captions,
        "caption_style": request.caption_style,
        "updated_at": datetime.utcnow().isoformat(),
    }
    existing_meta["editor"] = editor_payload

    if isinstance(request.platform_meta, dict):
        for key, value in request.platform_meta.items():
            existing_meta[key] = value

    generation.video_platform_meta_json = json.dumps(existing_meta)

    if request.thumbnail_text is not None:
        generation.thumbnail_text = request.thumbnail_text

    if isinstance(request.seo, dict):
        if "title" in request.seo:
            generation.seo_title = request.seo.get("title")
        if "description" in request.seo:
            generation.seo_description = request.seo.get("description")

        tags = request.seo.get("tags")
        if isinstance(tags, list):
            generation.seo_tags = json.dumps(tags)
        elif isinstance(tags, str):
            generation.seo_tags = json.dumps([t.strip() for t in tags.split(",") if t.strip()])

        hashtags = request.seo.get("hashtags")
        if isinstance(hashtags, list):
            generation.seo_hashtags = json.dumps(hashtags)
        elif isinstance(hashtags, str):
            generation.seo_hashtags = json.dumps([h.strip() for h in hashtags.replace("\n", " ").split(" ") if h.strip()])

    await db.commit()
    return {"success": True, "video_id": generation.id}


@router.get("/video/history")
async def get_video_history(
    current_user: User = Depends(require_full_access_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(Generation)
        .where(and_(Generation.user_id == current_user.id, Generation.input_type == "video"))
        .order_by(Generation.created_at.desc())
        .limit(50)
    )
    rows = result.scalars().all()

    history = []
    for g in rows:
        try:
            history.append(_serialize_video_history_row(g, include_heavy=False))
        except Exception as exc:
            logger.warning(f"[video.history] Failed to serialize row id={getattr(g, 'id', None)}: {exc}")
            history.append(_serialize_video_history_row_fallback(g, warning=str(exc)))

    return history


def _safe_json_loads(value: Any, *, expected_type: type | None = None, default: Any = None):
    if not value:
        return default
    try:
        parsed = json.loads(value)
    except Exception:
        return default
    if expected_type is not None and not isinstance(parsed, expected_type):
        return default
    return parsed


def _downloadable_video_file(g: Generation) -> Optional[str]:
    if not g.video_file or g.status not in {"success", "completed"}:
        return None
    try:
        root_path = generated_root().resolve()
        file_path = (root_path / str(g.video_file)).resolve()
    except Exception:
        return None
    if root_path not in file_path.parents:
        return None
    if not file_path.exists() or not file_path.is_file():
        return None
    return str(g.video_file)


def _serialize_video_history_row(
    g: Generation,
    *,
    include_heavy: bool,
    warning: Optional[str] = None,
) -> dict[str, Any]:
    parsed_seo_tags = _safe_json_loads(g.seo_tags, expected_type=list, default=[]) or []
    parsed_seo_hashtags = _safe_json_loads(g.seo_hashtags, expected_type=list, default=[]) or []
    downloadable_file = _downloadable_video_file(g)
    downloadable = bool(downloadable_file)
    metadata_only = bool((g.status in {"success", "completed"}) and not g.video_file)
    release_warning = None
    if g.video_file and g.status in {"success", "completed"} and not downloadable_file:
        release_warning = "Generation metadata exists, but the final MP4 artifact is missing or outside the allowed output directory."

    payload = {
        "id": g.id,
        "run_id": g.video_run_id,
        "duration_seconds": g.video_duration_seconds,
        "file": g.video_file,
        "video_url": f"/api/generate/video/download/{quote(downloadable_file, safe='/')}" if downloadable else None,
        "download_url": f"/api/generate/video/download/{quote(downloadable_file, safe='/')}" if downloadable else None,
        "thumbnail_url": f"/api/generate/video/thumbnail/{quote(str(_relative_generated_asset_path(g.video_thumbnail) or ''), safe='/')}" if g.video_thumbnail else None,
        "created_at": g.created_at.isoformat() if g.created_at else None,
        "status": g.status,
        "metadata_only": metadata_only,
        "result_reason": g.error_message if metadata_only else None,
        "warning": warning or release_warning or g.error_message,
        "seo": {
            "title": g.seo_title,
            "description": g.seo_description,
            "tags": parsed_seo_tags,
            "hashtags": parsed_seo_hashtags,
            "thumbnail_text": g.thumbnail_text,
        },
        "costs": {
            "runway_credits_used": g.runway_credits_used or 0,
            "elevenlabs_credits_used": g.elevenlabs_credits_used or 0,
            "total_cost_usd": g.total_cost_usd or 0,
        },
    }

    if not include_heavy:
        payload.update({
            "parts": None,
            "plan": None,
            "scenes": None,
            "platform_meta": None,
            "editor": None,
        })
        return payload

    parsed_plan = _safe_json_loads(g.video_plan_json, expected_type=dict, default=None)
    parsed_meta = _safe_json_loads(g.video_platform_meta_json, expected_type=dict, default=None)

    parsed_scenes = _safe_json_loads(g.video_scenes_json, expected_type=list, default=None)
    if not parsed_scenes and isinstance(parsed_plan, dict):
        fallback_scenes = parsed_plan.get("scenes")
        if isinstance(fallback_scenes, list) and fallback_scenes:
            parsed_scenes = fallback_scenes

    payload.update({
        "parts": {
            "hook": (parsed_plan or {}).get("hook"),
            "body": (parsed_plan or {}).get("body"),
            "cta": (parsed_plan or {}).get("cta"),
        } if isinstance(parsed_plan, dict) else None,
        "plan": parsed_plan,
        "scenes": parsed_scenes,
        "platform_meta": parsed_meta,
        "editor": (parsed_meta or {}).get("editor") if isinstance(parsed_meta, dict) else None,
    })
    return payload


def _serialize_video_history_row_fallback(g: Generation, warning: Optional[str] = None) -> dict[str, Any]:
    downloadable_file = _downloadable_video_file(g)
    downloadable = bool(downloadable_file)
    metadata_only = bool((g.status in {"success", "completed"}) and not g.video_file)
    release_warning = None
    if g.video_file and g.status in {"success", "completed"} and not downloadable_file:
        release_warning = "Generation metadata exists, but the final MP4 artifact is missing or outside the allowed output directory."
    return {
        "id": g.id,
        "run_id": g.video_run_id,
        "duration_seconds": g.video_duration_seconds,
        "file": g.video_file,
        "video_url": f"/api/generate/video/download/{quote(downloadable_file, safe='/')}" if downloadable else None,
        "download_url": f"/api/generate/video/download/{quote(downloadable_file, safe='/')}" if downloadable else None,
        "thumbnail_url": f"/api/generate/video/thumbnail/{quote(str(_relative_generated_asset_path(g.video_thumbnail) or ''), safe='/')}" if g.video_thumbnail else None,
        "created_at": g.created_at.isoformat() if g.created_at else None,
        "status": g.status,
        "metadata_only": metadata_only,
        "result_reason": g.error_message if metadata_only else None,
        "warning": warning or release_warning or g.error_message,
        "seo": {
            "title": g.seo_title,
            "description": g.seo_description,
            "tags": [],
            "hashtags": [],
            "thumbnail_text": g.thumbnail_text,
        },
        "costs": {
            "runway_credits_used": g.runway_credits_used or 0,
            "elevenlabs_credits_used": g.elevenlabs_credits_used or 0,
            "total_cost_usd": g.total_cost_usd or 0,
        },
        "parts": None,
        "plan": None,
        "scenes": None,
        "platform_meta": None,
        "editor": None,
    }


@router.get("/video/history/{generation_id}")
async def get_video_history_item(
    generation_id: int,
    current_user: User = Depends(require_full_access_user),
    db: AsyncSession = Depends(get_db),
):
    row = await db.execute(
        select(Generation).where(
            and_(
                Generation.id == generation_id,
                Generation.user_id == current_user.id,
                Generation.input_type == "video",
            )
        )
    )
    generation = row.scalar_one_or_none()
    if not generation:
        raise HTTPException(status_code=404, detail="Video history item not found")

    try:
        return _serialize_video_history_row(generation, include_heavy=True)
    except Exception as exc:
        logger.warning(f"[video.history.detail] Failed to serialize row id={generation_id}: {exc}")
        return _serialize_video_history_row_fallback(generation, warning=str(exc))


def _delete_generation_assets(generation: Generation) -> None:
    delete_generation_assets(
        video_file=generation.video_file,
        video_thumbnail=generation.video_thumbnail,
        video_run_id=generation.video_run_id,
    )


async def _delete_video_history_item_core(
    generation_id: int,
    current_user: User = Depends(require_full_access_user),
    db: AsyncSession = Depends(get_db),
):
    row = await db.execute(
        select(Generation).where(
            and_(
                Generation.id == generation_id,
                Generation.user_id == current_user.id,
                Generation.input_type == "video",
            )
        )
    )
    generation = row.scalar_one_or_none()
    if not generation:
        raise HTTPException(status_code=404, detail="Video history item not found")
    if generation.status in {"queued", "processing"}:
        raise HTTPException(status_code=409, detail="Cannot delete a video that is currently processing")

    _delete_generation_assets(generation)
    await db.delete(generation)
    await db.commit()
    _task_progress.pop(generation_id, None)

    return {
        "success": True,
        "deleted_id": generation_id,
        "message": "Video and related generated assets deleted.",
    }


@router.delete("/video/{generation_id}")
async def delete_video_history_item(
    generation_id: int,
    current_user: User = Depends(require_full_access_user),
    db: AsyncSession = Depends(get_db),
):
    return await _delete_video_history_item_core(generation_id=generation_id, current_user=current_user, db=db)


@router.delete("/video/history/{generation_id}")
async def delete_video_history_item_legacy_path(
    generation_id: int,
    current_user: User = Depends(require_full_access_user),
    db: AsyncSession = Depends(get_db),
):
    # Backward-compatible alias path for clients that target /video/history/{id}.
    return await _delete_video_history_item_core(generation_id=generation_id, current_user=current_user, db=db)


@router.get("/analytics")
async def get_analytics(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_full_access_user),
):
    total_videos_result = await db.execute(
        select(func.count(Generation.id)).where(
            and_(Generation.user_id == current_user.id, Generation.input_type == "video")
        )
    )
    total_videos = int(total_videos_result.scalar() or 0)

    runway_credits_result = await db.execute(
        select(func.sum(Generation.runway_credits_used)).where(
            and_(Generation.user_id == current_user.id, Generation.input_type == "video")
        )
    )
    runway_credits = float(runway_credits_result.scalar() or 0.0)

    avg_cost_result = await db.execute(
        select(func.avg(Generation.total_cost_usd)).where(
            and_(Generation.user_id == current_user.id, Generation.input_type == "video")
        )
    )
    avg_cost = float(avg_cost_result.scalar() or 0.0)

    recent_rows = await db.execute(
        select(Generation)
        .where(and_(Generation.user_id == current_user.id, Generation.input_type == "video"))
        .order_by(Generation.created_at.desc())
        .limit(20)
    )
    recent = recent_rows.scalars().all()

    return {
        "totalVideos": total_videos,
        "runwayCreditsUsed": round(runway_credits, 2),
        "avgCostPerVideo": round(avg_cost, 4),
        "recentVideos": [
            {
                "id": r.id,
                "title": r.seo_title,
                "duration": r.video_duration_seconds,
                "runwayCredits": r.runway_credits_used or 0,
                "totalCost": r.total_cost_usd or 0,
                "views": r.youtube_views or 0,
                "roi": round(((r.youtube_views or 0) * 0.001) / r.total_cost_usd, 2) if (r.total_cost_usd or 0) > 0 else None,
            }
            for r in recent
        ],
    }


@router.get("/video/credits")
async def get_api_credit_balances(current_user: User = Depends(require_full_access_user)):
    """Return live API credit balances for Runway ML, ElevenLabs, and Gemini. Cached 5 min."""
    from utils.runwayml_client import RUNWAYML_API_VERSION

    now = _time.time()

    # Gate 5: dry-run makes ZERO paid calls and ZERO hidden probes.
    # With the VIDEO_GENERATION_DRY_RUN brake on, the live probes
    # below (Runway balance, ElevenLabs usage, HuggingFace whoami +
    # inference probe) are ALL skipped — the endpoint reports "skipped"
    # instead of calling out. This check runs BEFORE the cache read, so
    # a live result cached before dry-run was enabled is never served
    # as a dry-run reading, and the skipped result is never written
    # into the cache. The Gemini figure is an in-process counter (no
    # network), so it is still reported.
    if is_video_dry_run_enabled():
        try:
            from integrations.gemini_images import _gemini_used_today

            gemini_status = {
                "used_today": _gemini_used_today,
                "daily_quota": int(os.getenv("GEMINI_DAILY_QUOTA", "500")),
                "ok": True,
                "error": None,
            }
        except Exception as exc:
            gemini_status = {
                "used_today": None,
                "daily_quota": None,
                "ok": False,
                "error": str(exc)[:80],
            }
        skipped = "Dry run — live probe skipped (VIDEO_GENERATION_DRY_RUN=1)"
        return {
            "runway": {"balance": None, "ok": False, "error": skipped},
            "elevenlabs": {
                "used": None,
                "limit": None,
                "remaining": None,
                "ok": False,
                "error": skipped,
            },
            "gemini": gemini_status,
            "huggingface": {"ok": False, "model": None, "error": skipped},
        }

    if _credits_cache["data"] is not None and now < _credits_cache["expires"]:
        return _credits_cache["data"]

    result: dict = {
        "runway": {"balance": None, "ok": False, "error": None},
        "elevenlabs": {"used": None, "limit": None, "remaining": None, "ok": False, "error": None},
        "gemini": {"used_today": None, "daily_quota": None, "ok": False, "error": None},
        "huggingface": {"ok": False, "model": None, "error": None},
    }

    # --- Runway ML ---
    runway_key = os.getenv("RUNWAYML_API_KEY")
    if runway_key:
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                resp = await client.get(
                    "https://api.dev.runwayml.com/v1/team",
                    headers={
                        "Authorization": f"Bearer {runway_key}",
                        "X-Runway-Version": RUNWAYML_API_VERSION,
                    },
                )
            if resp.status_code == 200:
                data = resp.json()
                balance = data.get("creditBalance") or data.get("credits") or data.get("balance")
                result["runway"] = {"balance": balance, "ok": True, "error": None}
            else:
                result["runway"]["error"] = f"HTTP {resp.status_code}"
        except Exception as exc:
            result["runway"]["error"] = str(exc)[:80]
    else:
        result["runway"]["error"] = "API key not configured"

    # --- ElevenLabs ---
    el_key = os.getenv("ELEVENLABS_API_KEY")
    if el_key:
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                resp = await client.get(
                    "https://api.elevenlabs.io/v1/user",
                    headers={"xi-api-key": el_key},
                )
            if resp.status_code == 200:
                data = resp.json()
                sub = data.get("subscription") or {}
                used = sub.get("character_count")
                limit = sub.get("character_limit")
                remaining = (limit - used) if (limit is not None and used is not None) else None
                result["elevenlabs"] = {
                    "used": used,
                    "limit": limit,
                    "remaining": remaining,
                    "ok": True,
                    "error": None,
                }
            else:
                result["elevenlabs"]["error"] = f"HTTP {resp.status_code}"
        except Exception as exc:
            result["elevenlabs"]["error"] = str(exc)[:80]
    else:
        result["elevenlabs"]["error"] = "API key not configured"

    # --- Gemini (in-process daily generation counter) ---
    try:
        from integrations.gemini_images import _gemini_used_today
        result["gemini"] = {
            "used_today": _gemini_used_today,
            "daily_quota": int(os.getenv("GEMINI_DAILY_QUOTA", "500")),
            "ok": True,
            "error": None,
        }
    except Exception as exc:
        result["gemini"]["error"] = str(exc)[:80]

    # --- HuggingFace ---
    hf_token = os.getenv("HF_TOKEN", "").strip()
    hf_model = os.getenv("HF_IMAGE_MODEL", "black-forest-labs/FLUX.1-schnell")
    if hf_token:
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                resp = await client.get(
                    "https://huggingface.co/api/whoami",
                    headers={"Authorization": f"Bearer {hf_token}"},
                )
            if resp.status_code == 200:
                data = resp.json()
                result["huggingface"] = {
                    "ok": True,
                    "model": hf_model,
                    "username": data.get("name") or data.get("fullname"),
                    "error": None,
                }
            else:
                # Fine-grained tokens may not have permission for /api/whoami,
                # but still be valid for inference. Probe router inference directly.
                try:
                    probe_headers = {
                        "Authorization": f"Bearer {hf_token}",
                        "Content-Type": "application/json",
                        "Accept": "image/png",
                    }
                    probe_payload = {
                        "inputs": "simple portrait",
                        "parameters": {
                            "width": 64,
                            "height": 64,
                            "num_inference_steps": 1,
                            "guidance_scale": 0.0,
                        },
                    }
                    async with httpx.AsyncClient(timeout=20.0) as client:
                        probe = await client.post(
                            f"https://router.huggingface.co/hf-inference/models/{hf_model}",
                            headers=probe_headers,
                            json=probe_payload,
                        )

                    if probe.status_code in (200, 503):
                        # 503 means model cold-start loading, but token auth is accepted.
                        result["huggingface"] = {
                            "ok": True,
                            "model": hf_model,
                            "username": None,
                            "error": None,
                        }
                    elif probe.status_code == 401:
                        result["huggingface"]["error"] = "HTTP 401 — token invalid for HF inference"
                    else:
                        result["huggingface"]["error"] = f"HTTP {probe.status_code} — token present but inference probe failed"
                except Exception as probe_exc:
                    result["huggingface"]["error"] = f"whoami={resp.status_code}; probe error: {str(probe_exc)[:60]}"
        except Exception as exc:
            result["huggingface"]["error"] = str(exc)[:80]
    else:
        result["huggingface"]["error"] = "HF_TOKEN not set in .env"

    _credits_cache["data"] = result
    _credits_cache["expires"] = now + 300.0  # cache 5 minutes
    return result


async def _generate_single_video_background(batch_id: str, request: GenerateVideoRequest, user_id: int):
    """Background batch worker. Keeps requests serial in-process and avoids burning credits during development unless explicitly invoked."""
    async with AsyncSessionLocal() as session:
        seed_script = (request.full_script or request.script or "")[:5000]
        # Create processing placeholder row so status endpoint can see progress.
        placeholder = Generation(
            user_id=user_id,
            input_type="video",
            input_content=seed_script,
            status="processing",
            batch_id=batch_id,
            topic=seed_script[:120],
        )
        session.add(placeholder)
        await session.commit()
        await session.refresh(placeholder)

        try:
            dry_run = is_video_dry_run_enabled()
            authoritative_script = (request.full_script or request.script or "").strip()
            parts = parse_script(full_script=authoritative_script, hook=request.hook, body=request.body, cta=request.cta)
            duration_seconds = resolve_duration_seconds(parts, request.duration_seconds)
            assert_video_duration_allowed(duration_seconds)
            run_id = new_run_id()
            # Gate 6: strip [HOOK]/[BODY]/[CTA] labels BEFORE TTS — the
            # raw authoritative_script is the marked plan script, and
            # the voice must never read the markers aloud. The parsed
            # parts fallback is already label-free.
            script_text = strip_script_labels(authoritative_script) or f"{parts.hook} {parts.body} {parts.cta}"

            audio_path = None
            tts_result = None  # Gate 5: the actual TTS provider (for honest billing)
            if dry_run:
                print("[DRY-RUN] Skipping ElevenLabs TTS in background batch generation.")
            else:
                tts_result = generate_voice(VoiceGenRequest(text=script_text))
                audio_path = tts_result.audio_file if tts_result and tts_result.audio_file else None

            scenes = build_scene_plan(parts, duration_seconds=duration_seconds)
            for scene in scenes:
                _log_scene_text_check(
                    scene_idx=getattr(scene, "idx", 0),
                    subtitle=getattr(scene, "subtitle", "") or getattr(scene, "source_text", ""),
                    on_screen_text=getattr(scene, "on_screen_text", "") or getattr(scene, "subtitle", ""),
                    visual_description=getattr(scene, "visual_description", ""),
                )
            scenes = await run_with_render_timeout(
                fetch_scene_clips(
                    scenes,
                    run_id=run_id,
                    mode="stock" if dry_run else (request.scene_mode or "stock"),
                    available_credits=float(os.getenv("RUNWAYML_AVAILABLE_CREDITS", "750")),
                )
            )
            render_result = await run_with_render_timeout(
                asyncio.to_thread(assemble_video, scenes, run_id=run_id, audio_path=audio_path)
            )

            # Gate 5 — cost integrity (see /video/free for the same
            # reasoning): Runway actual is the credits of the scenes
            # whose clip really came from Runway, not the planned
            # estimate; ElevenLabs bills ONLY when the delivered voice
            # actually came from ElevenLabs. The old code billed
            # len(script_text) for every non-dry-run video, including
            # free-TTS ones. This worker's request tries ElevenLabs
            # first (GenerateVideoRequest.tts_provider defaults to
            # "elevenlabs"), so the planned figure is the script length.
            runway_credits_planned = round(
                sum(float(getattr(s, "credits_cost", 0.0) or 0.0) for s in scenes), 2
            )
            runway_credits_used = (
                0.0 if dry_run else runway_actual_credits(scenes)
            )
            elevenlabs_chars_planned = elevenlabs_chars_for(
                text=script_text, requested_provider=request.tts_provider
            )
            elevenlabs_chars = elevenlabs_chars_for(
                text=script_text,
                requested_provider=request.tts_provider,
                actual_provider=getattr(tts_result, "provider", None)
                if tts_result is not None
                else None,
                dry_run=dry_run,
            )
            runway_cost = runway_cost_usd(runway_credits_used)
            elevenlabs_cost = elevenlabs_cost_usd(elevenlabs_chars)
            total_cost = round(runway_cost + elevenlabs_cost, 4)

            seo_metadata = None
            try:
                seo_metadata = await generate_youtube_metadata(
                    script=script_text,
                    niche=request.niche or "general",
                    duration=duration_seconds,
                )
            except Exception:
                seo_metadata = None

            placeholder.status = "success"
            placeholder.video_run_id = run_id
            placeholder.video_file = Path(render_result["video_path"]).name
            placeholder.video_duration_seconds = duration_seconds
            placeholder.video_thumbnail = render_result.get("thumbnail_path")
            placeholder.video_scenes_json = json.dumps(make_scene_response(scenes))
            placeholder.runway_credits_used = runway_credits_used
            placeholder.elevenlabs_credits_used = elevenlabs_chars
            placeholder.total_cost_usd = total_cost
            placeholder.seo_title = (seo_metadata or {}).get("title") if isinstance(seo_metadata, dict) else None
            placeholder.seo_description = (seo_metadata or {}).get("description") if isinstance(seo_metadata, dict) else None
            placeholder.seo_tags = json.dumps((seo_metadata or {}).get("tags", [])) if isinstance(seo_metadata, dict) else None
            placeholder.seo_hashtags = json.dumps((seo_metadata or {}).get("hashtags", [])) if isinstance(seo_metadata, dict) else None
            placeholder.thumbnail_text = (seo_metadata or {}).get("thumbnail_text") if isinstance(seo_metadata, dict) else None

            # Gate 5: the ledger is the record of spend (planned +
            # actual); the placeholder cost fields above are the
            # actuals, re-synced from the ledger by record_costs().
            await record_costs(
                session,
                generation=placeholder,
                provider="runway",
                resource=f"runway video generation ({len(scenes)} scenes, {request.scene_mode or 'stock'})",
                credits_planned=runway_credits_planned,
                cost_usd_planned=runway_cost_usd(runway_credits_planned),
                credits_actual=runway_credits_used,
                cost_usd_actual=runway_cost,
            )
            await record_costs(
                session,
                generation=placeholder,
                provider="elevenlabs",
                resource=f"elevenlabs tts ({elevenlabs_chars_planned} chars)",
                credits_planned=elevenlabs_chars_planned,
                cost_usd_planned=elevenlabs_cost_usd(elevenlabs_chars_planned),
                credits_actual=elevenlabs_chars,
                cost_usd_actual=elevenlabs_cost,
            )

            await session.commit()
        except Exception as exc:
            placeholder.status = "failed"
            placeholder.error_message = str(exc)[:500]
            await session.commit()


@router.post("/video/batch")
async def generate_batch_videos(
    request: BatchVideoRequest,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(require_video_render_access),
    db: AsyncSession = Depends(get_db),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    """Queue a batch of videos (one per topic).

    Gate 4: the batch is now a durable ``BatchJob`` row (same as
    POST /api/batch/generate) — ``total`` is the number of topics in the
    batch, recorded up front, so a batch killed mid-flight can never
    report a smaller total and look complete. Per-video state lives in
    the placeholder ``Generation`` rows, exactly as before. A repeat
    submit with the same Idempotency-Key returns the original batch.
    Response shape is unchanged for the frontend (Video Studio polls
    GET /video/batch/{batch_id}).
    """
    if not request.topics:
        raise HTTPException(status_code=400, detail="Please provide at least one topic")
    assert_video_duration_allowed(request.duration)

    if idempotency_key:
        existing = await find_batch_by_idempotency_key(db, current_user.id, idempotency_key)
        if existing is not None:
            return {
                "batch_id": existing.id,
                "total_videos": existing.total_videos,
                "status": existing.status,
                "duplicate": True,
            }

    batch_id = str(uuid.uuid4())
    render_token = await acquire_render_slot()
    try:
        await create_batch_row(
            db,
            batch_id=batch_id,
            user_id=current_user.id,
            total=len(request.topics),
            topics=list(request.topics),
            niche=request.niche,
            idempotency_key=idempotency_key,
        )
    except IntegrityError:
        # Lost a race with an identical submit; return the original batch.
        await db.rollback()
        existing = await find_batch_by_idempotency_key(db, current_user.id, idempotency_key)
        await release_render_slot(render_token)
        if existing is not None:
            return {
                "batch_id": existing.id,
                "total_videos": existing.total_videos,
                "status": existing.status,
                "duplicate": True,
            }
        raise
    background_tasks.add_task(
        _generate_batch_videos_with_slot,
        render_token,
        batch_id,
        request,
        current_user.id,
    )

    return {
        "batch_id": batch_id,
        "total_videos": len(request.topics),
        "status": "queued",
        "duplicate": False,
    }


async def _generate_batch_videos_with_slot(
    render_token: object,
    batch_id: str,
    request: BatchVideoRequest,
    user_id: int,
):
    try:
        first = True
        for topic in request.topics:
            # A batch cancelled (DELETE /api/jobs/{id}) while queued stops
            # here — the remaining topics are never attempted.
            async with AsyncSessionLocal() as session:
                if await batch_is_cancelled(session, batch_id):
                    break
            if first:
                async with AsyncSessionLocal() as session:
                    await mark_batch_processing(session, batch_id)
                first = False
            task_request = GenerateVideoRequest(
                script=topic,
                duration_seconds=request.duration,
                scene_mode=request.style,
                niche=request.niche,
            )
            try:
                await run_with_render_timeout(
                    _generate_single_video_background(batch_id, task_request, user_id)
                )
            except TimeoutError as exc:
                async with AsyncSessionLocal() as session:
                    from sqlalchemy import update as sa_update
                    await session.execute(
                        sa_update(Generation)
                        .where(and_(Generation.batch_id == batch_id, Generation.status == "processing"))
                        .values(status="failed", error_message=f"Video render exceeded timeout: {exc}"[:500])
                    )
                    await session.commit()
            # Recompute the batch counters + terminal status from the
            # Generation rows after every item (partial results kept;
            # a killed batch stays non-terminal until startup recovery).
            async with AsyncSessionLocal() as session:
                await refresh_batch_progress(session, batch_id)
    finally:
        await release_render_slot(render_token)


@router.get("/video/batch/{batch_id}")
async def get_batch_status(
    batch_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_full_access_user),
):
    """Poll batch progress (Video Studio).

    Gate 4: ``total`` comes from the BatchJob row — the number of rows in
    the batch, recorded when it was queued — never from the number of
    Generation rows attempted so far. A batch killed after 3 of 10 videos
    reports total=10, completed=3, status="failed" (after startup
    recovery), never 3/3 "complete". Batches created before Gate 4 have
    no BatchJob row; for those the total is the rows seen so far and the
    status is derived from the rows (documented fallback, not the norm).
    """
    batch_result = await db.execute(
        select(BatchJob).where(
            BatchJob.id == batch_id, BatchJob.user_id == current_user.id
        )
    )
    batch = batch_result.scalar_one_or_none()

    rows = await db.execute(
        select(Generation)
        .where(and_(Generation.batch_id == batch_id, Generation.user_id == current_user.id))
        .order_by(Generation.created_at.asc())
    )
    videos = rows.scalars().all()

    completed = sum(1 for v in videos if v.status == "success")
    failed = sum(1 for v in videos if v.status == "failed")
    processing = sum(1 for v in videos if v.status == "processing")

    if batch is not None:
        total = batch.total_videos or 0
        status = batch.status
    else:
        total = len(videos)
        status = "processing" if processing else ("done" if videos else "unknown")

    return {
        "batch_id": batch_id,
        "status": status,
        "total": total,
        "completed": completed,
        "failed": failed,
        "processing": processing,
        "videos": [
            {
                "id": v.id,
                "topic": v.topic,
                "status": v.status,
                "video_url": f"/api/generate/video/download/{quote(str(v.video_file), safe='/')}" if v.video_file and v.status == "success" else None,
            }
            for v in videos
        ],
    }


@router.get("/video/download/{filename:path}")
async def download_generated_video(
    filename: str,
    current_user: User = Depends(require_full_access_user),
    db: AsyncSession = Depends(get_db),
):
    if not filename.lower().endswith(".mp4"):
        raise HTTPException(status_code=400, detail="Invalid file.")
    if ".." in filename or "\\" in filename:
        raise HTTPException(status_code=400, detail="Invalid filename.")

    row = await db.execute(
        select(Generation).where(
            and_(
                Generation.user_id == current_user.id,
                Generation.input_type == "video",
                Generation.video_file == filename,
                Generation.status.in_(["success", "completed"]),
            )
        )
    )
    generation = row.scalar_one_or_none()
    if not generation:
        raise HTTPException(status_code=404, detail="Video not found.")

    generated_root_path = generated_root()
    try:
        file_path = (generated_root_path / filename).resolve()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid filename.")
    if generated_root_path.resolve() not in file_path.parents:
        raise HTTPException(status_code=400, detail="Invalid filename.")
    if not file_path.exists() or not file_path.is_file():
        raise HTTPException(status_code=404, detail="Video not found.")

    return FileResponse(
        path=str(file_path),
        media_type="video/mp4",
        filename=filename,
    )


@router.get("/video/thumbnail/{filename:path}")
async def download_generated_thumbnail(
    filename: str,
    current_user: User = Depends(require_full_access_user),
    db: AsyncSession = Depends(get_db),
):
    if not filename.lower().endswith((".jpg", ".jpeg", ".png")):
        raise HTTPException(status_code=400, detail="Invalid file.")
    if ".." in filename or "\\" in filename:
        raise HTTPException(status_code=400, detail="Invalid filename.")

    row = await db.execute(
        select(Generation).where(
            and_(
                Generation.user_id == current_user.id,
                Generation.input_type == "video",
                Generation.video_thumbnail == filename,
                Generation.status.in_(["success", "completed"]),
            )
        )
    )
    generation = row.scalar_one_or_none()
    if not generation:
        raise HTTPException(status_code=404, detail="Thumbnail not found.")

    generated_root_path = generated_root()
    try:
        file_path = (generated_root_path / filename).resolve()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid filename.")
    if generated_root_path.resolve() not in file_path.parents:
        raise HTTPException(status_code=400, detail="Invalid filename.")
    if not file_path.exists() or not file_path.is_file():
        raise HTTPException(status_code=404, detail="Thumbnail not found.")

    media_type = "image/png" if filename.lower().endswith(".png") else "image/jpeg"
    return FileResponse(path=str(file_path), media_type=media_type, filename=filename)


def _resolve_generated_file(value: str | None) -> Path | None:
    """Resolve a stored video/thumbnail path under generated_root().

    Same containment rule as the single-file download endpoints:
    the resolved path must stay under the generated root. Returns
    None for an empty value, a path that escapes the root, or a
    missing file.
    """
    if not value:
        return None
    generated_root_path = generated_root()
    try:
        candidate = Path(str(value))
        file_path = (
            candidate.resolve()
            if candidate.is_absolute()
            else (generated_root_path / candidate).resolve()
        )
    except Exception:
        return None
    if generated_root_path.resolve() not in file_path.parents:
        return None
    if not file_path.exists() or not file_path.is_file():
        return None
    return file_path


def _export_stage_timings(db, generation) -> dict | None:
    """Stage breakdown for an export bundle's metadata; None if unavailable.

    Rows are keyed by batch_id when the render had one, else the
    generation id, so both are read. Never raises.
    """
    try:
        import sqlite3

        from utils.render_stages import (
            db_path_from_session_url,
            resolve_db_path,
            stage_breakdown,
        )

        db_path = None
        try:
            db_path = db_path_from_session_url(str(db.sync_session.bind.url))
        except Exception:
            pass
        db_path = db_path or resolve_db_path()
        if db_path is None:
            return None
        conn = sqlite3.connect(str(db_path), timeout=10.0)
        try:
            return stage_breakdown(
                conn, [generation.batch_id, generation.id]
            )
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 — metadata must not fail export
        print(f"[EXPORT] stage timings unavailable: {exc}")
        return None


@router.get("/video/{generation_id}/export-bundle")
async def download_export_bundle(
    generation_id: int,
    current_user: User = Depends(require_full_access_user),
    db: AsyncSession = Depends(get_db),
):
    """Phase 4, Gate 2 — one-download export bundle (read-only).

    Returns a zip of MP4 + thumbnail + metadata JSON for one
    generation. This endpoint did NOT exist before Gate 2: the old
    mapping claimed Phase 2 delivered "MP4 + thumbnail + metadata,
    one download", but only the three separate downloads existed
    (``/video/download``, ``/video/thumbnail``, and the metadata in
    ``/video/history/{id}``) — no single-download bundle. Verified
    by grep before building; see the Gate 2 report.

    Unlike ``/video/download``, this does NOT require
    ``input_type == "video"``: shot-plan renders store
    ``input_type == "text"`` with a ``video_file`` set, and the
    bundle is the one download for those generations too. It does
    require a finished generation (``success`` / ``completed``)
    with a video file on disk. A missing thumbnail is omitted
    from the zip (and noted in metadata.json) rather than failing
    the whole bundle — the video is the bundle; the thumbnail is
    an extra. Anything else missing is a 404.
    """
    row = await db.execute(
        select(Generation).where(
            and_(
                Generation.user_id == current_user.id,
                Generation.id == generation_id,
                Generation.status.in_(["success", "completed"]),
            )
        )
    )
    generation = row.scalar_one_or_none()
    if not generation or not generation.video_file:
        raise HTTPException(status_code=404, detail="Video not found.")

    # Phase 4, Gate 5 — a failing technical QA check blocks export.
    # No report (a render from before Gate 5) means nothing to block
    # on; a recorded override unblocks. 409 names the failed checks
    # instead of failing silently.
    qa_report = report_from_json(generation.qa_report_json)
    if qa_report is not None and is_export_blocked(qa_report):
        raise HTTPException(
            status_code=409,
            detail=(
                "Export blocked by the QA report: technical check(s) "
                f"{', '.join(qa_report.get('technical_failed') or [])} "
                "failed. Record an override with a reason "
                "(POST /api/creative/shot-plan/{plan_id}/qa-override) "
                "to export anyway."
            ),
        )

    video_path = _resolve_generated_file(generation.video_file)
    if video_path is None:
        raise HTTPException(status_code=404, detail="Video not found.")
    thumbnail_path = _resolve_generated_file(generation.video_thumbnail)

    metadata = {
        "generation_id": generation.id,
        "topic": generation.topic,
        "status": generation.status,
        "input_type": generation.input_type,
        "video_duration_seconds": generation.video_duration_seconds,
        "video_file": video_path.name,
        "thumbnail_included": thumbnail_path is not None,
        "total_cost_usd": generation.total_cost_usd,
        "runway_credits_used": generation.runway_credits_used,
        "elevenlabs_credits_used": generation.elevenlabs_credits_used,
        "created_at": (
            generation.created_at.isoformat()
            if generation.created_at is not None
            else None
        ),
    }
    # Issue #145: form options recorded with the shot-plan render.
    try:
        _plan_json = json.loads(generation.video_plan_json or "null")
    except (TypeError, ValueError):
        _plan_json = None
    _form_opts = (
        _plan_json.get("form_options") if isinstance(_plan_json, dict) else None
    )
    _form_opts = _form_opts if isinstance(_form_opts, dict) else {}
    thumb_text = _form_opts.get("thumbnail_text") or generation.thumbnail_text
    if thumb_text:
        metadata["thumbnail_text"] = thumb_text
    if _form_opts.get("style_preset"):
        metadata["style_preset"] = _form_opts["style_preset"]
    # Issue #152: requested vs actual voice, only what was recorded.
    _vd = (
        _plan_json.get("voice_delivery") if isinstance(_plan_json, dict) else None
    )
    _vd = _vd if isinstance(_vd, dict) else {}
    _voice_meta = {
        "preset": _form_opts.get("voice_preset") or _vd.get("preset"),
        **{
            k: _vd.get(k)
            for k in (
                "requested_provider", "requested_voice", "actual_provider",
                "actual_voice", "wpm", "target_wpm", "in_band",
            )
        },
    }
    _voice_meta = {k: v for k, v in _voice_meta.items() if v is not None}
    if _voice_meta:
        metadata["voice"] = _voice_meta
    # Issue #143: where the hook clip came from (first scene at render
    # time; real plans number scenes from 1, so take the min idx).
    _plan_scenes = (
        _plan_json.get("scenes") if isinstance(_plan_json, dict) else None
    )
    _dict_scenes = [
        s for s in (_plan_scenes or []) if isinstance(s, dict)
    ]
    _scene0 = min(
        _dict_scenes,
        key=lambda s: s.get("idx") if isinstance(s.get("idx"), int) else 1 << 30,
        default=None,
    )
    _hook_src = (_scene0 or {}).get("asset_source")
    metadata["hook_clip"] = {
        "requested": bool(_form_opts.get("ai_hook_clip")),
        "source": _hook_src if _hook_src in ("user-upload", "runway") else "none",
        "scene_idx": (_scene0 or {}).get("idx", 0),
    }

    # Task #140: motion engine requested + what Remotion actually did
    # (only recorded values; nothing is inferred).
    if _form_opts.get("motion_engine"):
        metadata["motion_engine"] = _form_opts["motion_engine"]
    _rem = _plan_json.get("remotion") if isinstance(_plan_json, dict) else None
    if isinstance(_rem, dict):
        metadata["remotion"] = {
            k: _rem[k] for k in ("enabled", "scenes_rendered", "fallbacks") if k in _rem
        }

    # Issue #147: per-stage render timing breakdown (non-fatal).
    _stage_timings = _export_stage_timings(db, generation)
    if _stage_timings:
        metadata["stage_timings"] = _stage_timings

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.write(video_path, arcname=video_path.name)
        if thumbnail_path is not None:
            zf.write(thumbnail_path, arcname=thumbnail_path.name)
        zf.writestr(
            "metadata.json",
            json.dumps(metadata, indent=2, sort_keys=True),
        )
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={
            "Content-Disposition": (
                f'attachment; filename="threadangle-{generation.id}-bundle.zip"'
            )
        },
    )
