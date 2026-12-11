import os
import re
import requests
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from utils.render_guard import require_video_render_access


def _post_process_voice(file_path: str) -> None:
    """Tighten long pauses and normalize loudness for short-form narration."""
    if os.getenv("VOICE_POSTPROCESS", "1") != "1":
        return
    if not os.path.exists(file_path):
        return

    import tempfile
    import subprocess

    target_dir = os.path.dirname(os.path.abspath(file_path)) or "."
    with tempfile.NamedTemporaryFile(suffix=".wav", dir=target_dir, delete=False) as tmp:
        tmp_out = tmp.name

    # Remove oversized pauses across the track, then normalize to short-form loudness.
    af_primary = (
        "silenceremove=start_periods=1:start_duration=0.03:start_threshold=-42dB:"
        "stop_periods=-1:stop_duration=0.20:stop_threshold=-42dB:stop_silence=0.10,"
        "loudnorm=I=-16:TP=-1.5:LRA=10"
    )
    af_fallback = (
        "silenceremove=stop_periods=-1:stop_duration=0.30:stop_threshold=-40dB,"
        "loudnorm=I=-16:TP=-1.5:LRA=11"
    )

    try:
        try:
            subprocess.run(
                ["ffmpeg", "-y", "-i", file_path, "-af", af_primary, tmp_out],
                check=True,
                timeout=90,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            subprocess.run(
                ["ffmpeg", "-y", "-i", file_path, "-af", af_fallback, tmp_out],
                check=True,
                timeout=90,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        if os.path.exists(tmp_out) and os.path.getsize(tmp_out) > 1000:
            os.replace(tmp_out, file_path)
            print(f"[TTS] Post-processed audio: {file_path}")
        else:
            if os.path.exists(tmp_out):
                os.unlink(tmp_out)
    except Exception as exc:
        if os.path.exists(tmp_out):
            os.unlink(tmp_out)
        print(f"[TTS] Voice post-processing skipped: {exc}")

router = APIRouter(prefix="/api/generate", tags=["ViralVideo"])

# Premade voices confirmed working on ElevenLabs free tier (API key with TTS permission)
_ELEVENLABS_VOICE_NAMES: dict[str, str] = {
    "pNInz6obpgDQGcFmaJgB": "adam",
    "21m00Tcm4TlvDq8ikWAM": "rachel",
    "EXAVITQu4vr4xnSDxMaL": "bella",
    "AZnzlk1XvdvUeBnXmlld": "domi",
    "MF3mGyEYCl7XYWbV9V6O": "elli",
    "ErXwobaYiN019PkySvjV": "antoni",
    "TxGEqnHWrfWFTfGW9XjX": "josh",  # library voice — requires paid tier
}

class VoiceGenRequest(BaseModel):
    text: str
    voice_id: str = "pNInz6obpgDQGcFmaJgB"  # ElevenLabs "Adam" — confirmed working on free tier
    speed: float = 1.1
    model_id: str = "eleven_multilingual_v2"
    force_free: bool = False  # True = skip ElevenLabs, use free fallbacks regardless of API key
    allow_silent: bool = False
    kokoro_voice: Optional[str] = None  # Gate 7: per-scene Kokoro voice (af_heart / am_adam / af_bella); None = KOKORO_VOICE env or af_heart
    edge_voice: Optional[str] = None  # #152: Edge voice override (voice preset); None = EDGE_TTS_VOICE env default
    edge_rate: Optional[str] = None  # #152: Edge rate, e.g. "+8%"; None = Edge default pace

class VoiceGenResponse(BaseModel):
    audio_url: str
    audio_file: str
    provider: str
    warning: Optional[str] = None
    voice: Optional[str] = None  # actual voice delivered; None when the provider has no selectable voice

def _safe_voice(voice: str) -> str:
    """Voice name safe for a cache filename (letters/digits/_/- only)."""
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", voice or "default")[:32]
    return safe or "default"


def _cache_hit(path: str) -> bool:
    """A usable cached voice file: exists and is not a stub (<1000 bytes).

    Gate 7: the free-TTS cache was write-only (files were built and
    never read back). A hit returns the file without re-synthesizing.
    """
    return os.path.exists(path) and os.path.getsize(path) >= 1000


def _wait_for_audio_file(path: str, timeout: float = 3.0) -> None:
    """Wait until ``path`` exists, is non-stub, and its size is stable.

    pyttsx3's espeak driver returns from ``runAndWait()`` BEFORE the
    WAV is flushed (measured ~0.1s late on the VM, #148), so an
    immediate size check saw a missing/0-byte file and the provider
    failed spuriously. Returns on timeout too — ``_require_audio``
    then reports the genuine failure."""
    import time

    deadline = time.monotonic() + timeout
    last = -1
    while time.monotonic() < deadline:
        size = os.path.getsize(path) if os.path.exists(path) else 0
        if size >= 1000 and size == last:
            return
        last = size
        time.sleep(0.1)


def _require_audio(path: str, provider: str) -> int:
    """Validate synthesized audio size IMMEDIATELY after synthesis —
    before post-processing and before any "saved" log (#163). A
    missing/stub file (e.g. pyttsx3 writing 0 bytes) is a failure that
    names the provider and byte count; the bad file is removed so it
    can never be served as a cache hit. Returns the size on success."""
    size = os.path.getsize(path) if os.path.exists(path) else 0
    if size < 1000:
        try:
            if os.path.exists(path):
                os.unlink(path)
        except OSError:
            pass
        raise RuntimeError(
            f"{provider} produced missing or too-small audio ({size} bytes)"
        )
    return size


@router.get("/voice/test")
def test_elevenlabs_key():
    """Validate ElevenLabs API key without consuming any credits.
    A TTS-only restricted key returns 401 'missing_permissions' on /v1/user —
    that is the correct setup and is reported as OK here.
    """
    api_key = os.getenv("ELEVENLABS_API_KEY")
    if not api_key:
        return {"status": "no_key", "message": "ELEVENLABS_API_KEY is not set in .env"}
    try:
        # Try /v1/user first; TTS-only keys get 401 missing_permissions which means KEY IS VALID
        resp = requests.get(
            "https://api.elevenlabs.io/v1/user",
            headers={"xi-api-key": api_key},
            timeout=10,
        )
        if resp.status_code == 200:
            data = resp.json()
            sub = data.get("subscription") or {}
            return {
                "status": "ok",
                "user": data.get("first_name"),
                "tier": sub.get("tier"),
                "character_limit": sub.get("character_limit"),
                "characters_used": sub.get("character_count"),
                "tts_ready": True,
            }
        if resp.status_code == 401:
            detail = resp.json().get("detail") or {}
            if detail.get("status") == "missing_permissions":
                # Key is valid and correctly restricted to Text-to-Speech only
                return {
                    "status": "ok",
                    "message": "API key is valid. Restricted to Text-to-Speech (correct setup).",
                    "tts_ready": True,
                }
        return {"status": "error", "http_code": resp.status_code, "detail": resp.text[:400]}
    except Exception as ex:
        return {"status": "exception", "error": str(ex)}


@router.post(
    "/voice",
    response_model=VoiceGenResponse,
    dependencies=[Depends(require_video_render_access)],
)
def generate_voice(req: VoiceGenRequest):
    import hashlib, tempfile, subprocess
    api_key = os.getenv("ELEVENLABS_API_KEY")
    out_dir = "assets/voice_cache"
    os.makedirs(out_dir, exist_ok=True)
    text_hash = hashlib.sha256(req.text.encode("utf-8")).hexdigest()[:16]
    fallback_errors: list[str] = []

    # Try ElevenLabs if API key is set AND force_free is not requested
    if api_key and not req.force_free:
        voice_name = _ELEVENLABS_VOICE_NAMES.get(req.voice_id, req.voice_id[:8])
        el_filename = f"elevenlabs_{voice_name}_{text_hash}.wav"
        el_file_path = os.path.join(out_dir, el_filename)
        if _cache_hit(el_file_path):
            print(f"[TTS] ElevenLabs cache hit: {el_file_path}")
            return VoiceGenResponse(
                audio_url=f"/static/voice_cache/{el_filename}",
                audio_file=el_file_path,
                provider="elevenlabs",
                voice=req.voice_id,
            )
        url = f"https://api.elevenlabs.io/v1/text-to-speech/{req.voice_id}"
        headers = {
            "xi-api-key": api_key,
            "Content-Type": "application/json"
        }
        payload = {
            "text": req.text,
            "model_id": req.model_id,
            "voice_settings": {
                "stability": 0.5,
                "similarity_boost": 0.7,
                "style": 0.6,
                "use_speaker_boost": True,
                "speed": req.speed
            }
        }
        try:
            response = requests.post(url, headers=headers, json=payload, timeout=30)
            if response.status_code == 200:
                # Save as wav for MoviePy compatibility
                with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tmp_mp3:
                    tmp_mp3.write(response.content)
                    tmp_mp3_path = tmp_mp3.name
                try:
                    subprocess.run(
                        ["ffmpeg", "-y", "-i", tmp_mp3_path, el_file_path],
                        check=True, timeout=60,
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    )
                finally:
                    if os.path.exists(tmp_mp3_path):
                        os.unlink(tmp_mp3_path)
                _post_process_voice(el_file_path)
                print(f"[TTS] ElevenLabs audio saved: {el_file_path} ({os.path.getsize(el_file_path)} bytes)")
                return VoiceGenResponse(
                    audio_url=f"/static/voice_cache/{el_filename}",
                    audio_file=el_file_path,
                    provider="elevenlabs",
                    voice=req.voice_id,
                )
            else:
                print(f"[TTS] ElevenLabs non-200 response: HTTP {response.status_code} — {response.text[:200]}")
        except Exception as e:
            print(f"[TTS] ElevenLabs failed, falling back: {e}")

    # Kokoro (local, adopted only — Gate 7, DORMANT until the blind
    # comparison is won on the laptop): tried before Edge TTS, only
    # when KOKORO_ENABLED=1 AND the registry record is adopted AND
    # the model is installed. Anything less keeps Edge first — the
    # flag alone, adoption alone, or a missing file never routes a
    # scene to Kokoro. A failed Kokoro attempt (including the
    # absent-model refusal, which names the approved download
    # command) falls through to Edge TTS exactly as before.
    try:
        from utils.local_tts import kokoro_available, synthesize_kokoro

        if kokoro_available():
            kokoro_voice_name = (req.kokoro_voice or "").strip() or os.getenv(
                "KOKORO_VOICE", "af_heart"
            )
            kokoro_filename = (
                f"voice_kokoro_{_safe_voice(kokoro_voice_name)}_{text_hash}.wav"
            )
            kokoro_file_path = os.path.join(out_dir, kokoro_filename)
            if _cache_hit(kokoro_file_path):
                print(f"[TTS] Kokoro cache hit: {kokoro_file_path}")
                return VoiceGenResponse(
                    audio_url=f"/static/voice_cache/{kokoro_filename}",
                    audio_file=kokoro_file_path,
                    provider="kokoro",
                    voice=kokoro_voice_name,
                )
            synthesize_kokoro(req.text, kokoro_file_path, voice=kokoro_voice_name)
            _require_audio(kokoro_file_path, "Kokoro")
            _post_process_voice(kokoro_file_path)
            size = os.path.getsize(kokoro_file_path)
            print(f"[TTS] Kokoro audio saved: {kokoro_file_path} ({size} bytes)")
            return VoiceGenResponse(
                audio_url=f"/static/voice_cache/{kokoro_filename}",
                audio_file=kokoro_file_path,
                provider="kokoro",
                voice=kokoro_voice_name,
            )
    except Exception as e:
        fallback_errors.append(f"Kokoro failed: {e}")
        print(f"[TTS] Kokoro failed, trying Edge TTS: {e}")

    # Free fallback chain: Edge TTS (free, near-human) → gTTS → pyttsx3,
    # then optional explicit silent fallback.
    # Cache (Gate 7): keyed by text hash + provider + voice. The old
    # shared voice_free_<hash>.wav served EVERY free provider, so a
    # gTTS file could have been returned as Edge audio — each provider
    # now has its own file, and a hit returns it without
    # re-synthesizing.
    if req.force_free:
        print("[TTS] force_free=True - using free TTS fallbacks (no ElevenLabs credits consumed)")
    # --- Edge TTS: best free voice, no API key needed ---
    edge_voice = req.edge_voice or os.getenv("EDGE_TTS_VOICE", "en-US-GuyNeural")
    # Rate changes the audio, so it is part of the cache key — only when
    # set, so pre-#152 cache files (no rate) still hit.
    edge_rate_tag = f"_r{_safe_voice(req.edge_rate)}" if req.edge_rate else ""
    edge_filename = (
        f"voice_edge_tts_{_safe_voice(edge_voice)}{edge_rate_tag}_{text_hash}.wav"
    )
    edge_file_path = os.path.join(out_dir, edge_filename)
    if _cache_hit(edge_file_path):
        print(f"[TTS] Edge TTS cache hit: {edge_file_path}")
        return VoiceGenResponse(
            audio_url=f"/static/voice_cache/{edge_filename}",
            audio_file=edge_file_path,
            provider="edge_tts",
            voice=edge_voice,
        )
    try:
        from utils.edge_tts import generate_edge_tts_sync
        edge_mp3_path = os.path.join(out_dir, f"voice_edge_{text_hash}.mp3")
        # rate only when set, so the no-preset call shape is unchanged
        edge_kwargs = {"rate": req.edge_rate} if req.edge_rate else {}
        generate_edge_tts_sync(
            req.text, edge_mp3_path, voice=edge_voice, **edge_kwargs
        )
        subprocess.run(
            ["ffmpeg", "-y", "-i", edge_mp3_path, edge_file_path],
            check=True,
            timeout=60,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        _require_audio(edge_file_path, "Edge TTS")
        _post_process_voice(edge_file_path)
        size = os.path.getsize(edge_file_path)
        print(f"[TTS] Edge TTS audio saved: {edge_file_path} ({size} bytes)")
        return VoiceGenResponse(
            audio_url=f"/static/voice_cache/{edge_filename}",
            audio_file=edge_file_path,
            provider="edge_tts",
            voice=edge_voice,
        )
    except Exception as e:
        fallback_errors.append(f"Edge TTS failed: {e}")
        print(f"[TTS] Edge TTS failed, trying gTTS: {e}")
    finally:
        try:
            edge_mp3 = os.path.join(out_dir, f"voice_edge_{text_hash}.mp3")
            if os.path.exists(edge_mp3):
                os.unlink(edge_mp3)
        except Exception:
            pass
    gtts_filename = f"voice_gtts_{text_hash}.wav"
    gtts_file_path = os.path.join(out_dir, gtts_filename)
    if _cache_hit(gtts_file_path):
        print(f"[TTS] gTTS cache hit: {gtts_file_path}")
        return VoiceGenResponse(
            audio_url=f"/static/voice_cache/{gtts_filename}",
            audio_file=gtts_file_path,
            provider="gtts",
        )
    gtts_mp3_path = os.path.join(out_dir, f"voice_gtts_{text_hash}.mp3")
    try:
        try:
            from gtts import gTTS
        except ImportError as ie:
            fallback_errors.append(f"gTTS unavailable: {ie}")
            raise
        gTTS(text=req.text, lang="en").save(gtts_mp3_path)
        subprocess.run(
            ["ffmpeg", "-y", "-i", gtts_mp3_path, gtts_file_path],
            check=True,
            timeout=60,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        _require_audio(gtts_file_path, "gTTS")
        _post_process_voice(gtts_file_path)
        size = os.path.getsize(gtts_file_path)
        print(f"[TTS] gTTS audio saved: {gtts_file_path} ({size} bytes)")
        return VoiceGenResponse(
            audio_url=f"/static/voice_cache/{gtts_filename}",
            audio_file=gtts_file_path,
            provider="gtts",
        )
    except Exception as e:
        fallback_errors.append(f"gTTS failed: {e}")
        print(f"[TTS] gTTS failed, trying pyttsx3: {e}")
    finally:
        try:
            if os.path.exists(gtts_mp3_path):
                os.unlink(gtts_mp3_path)
        except Exception:
            pass
    pyttsx3_filename = f"voice_pyttsx3_{text_hash}.wav"
    pyttsx3_file_path = os.path.join(out_dir, pyttsx3_filename)
    if _cache_hit(pyttsx3_file_path):
        print(f"[TTS] pyttsx3 cache hit: {pyttsx3_file_path}")
        return VoiceGenResponse(
            audio_url=f"/static/voice_cache/{pyttsx3_filename}",
            audio_file=pyttsx3_file_path,
            provider="pyttsx3",
        )
    try:
        try:
            import pyttsx3
        except ImportError as ie:
            print(f"[TTS] pyttsx3 not installed: {ie}")
            fallback_errors.append(f"pyttsx3 unavailable: {ie}")
            raise HTTPException(
                status_code=500,
                detail=(
                    "pyttsx3 is not installed in the backend environment. "
                    "Install backend requirements and, on Ubuntu/systemd hosts, install espeak or espeak-ng voice packages. "
                    "Set VIDEO_ALLOW_SILENT_FALLBACK=1 only when an explicit silent-video fallback is acceptable."
                ),
            )
        engine = pyttsx3.init()
        engine.setProperty('rate', 180)
        engine.save_to_file(req.text, pyttsx3_file_path)
        engine.runAndWait()
        _wait_for_audio_file(pyttsx3_file_path)
        _require_audio(pyttsx3_file_path, "pyttsx3")
        _post_process_voice(pyttsx3_file_path)
        size = os.path.getsize(pyttsx3_file_path)
        print(f"[TTS] pyttsx3 audio saved: {pyttsx3_file_path} ({size} bytes)")
        return VoiceGenResponse(
            audio_url=f"/static/voice_cache/{pyttsx3_filename}",
            audio_file=pyttsx3_file_path,
            provider="pyttsx3"
        )
    except Exception as e:
        fallback_errors.append(f"pyttsx3 failed: {e}")
        print(f"[TTS] pyttsx3 failed: {e}")
        if req.allow_silent:
            reason = "Free TTS failed; silent fallback selected. " + " | ".join(fallback_errors[-3:])
            print(f"[TTS] {reason}")
            return VoiceGenResponse(audio_url="", audio_file="", provider="silent", warning=reason[:500])
        reason = " | ".join(fallback_errors[-4:]) or str(e)
        raise HTTPException(status_code=500, detail=f"Voice generation failed (free fallbacks): {reason}")
