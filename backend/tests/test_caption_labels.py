"""Gate 6 — HOOK/BODY/CTA labels never reach TTS text or captions;
caption MarginV is 500px (readiness §5 test_caption_labels.py).

The plan/preview script is stored WITH section markers:
    [HOOK]\\n...\\n\\n[BODY]\\n...\\n\\n[CTA]\\n...
They are structure for the planner, not words to speak. Two TTS sites
used to feed the raw marked script to the voice (the approved-preview
worker and the batch background worker), so the voice read "hook" aloud
and Whisper captioned it. The fix is a single strip helper
(utils.video_pipeline.strip_script_labels) applied at every TTS /
caption entry point.

Test-first note (Gate 6 task E2): this file was written BEFORE the fix,
and the strip/leak tests below FAILED against the unfixed code (no
strip_script_labels existed; the batch worker's TTS text contained the
markers). The fix then made them pass — see the gate report.
"""

from __future__ import annotations

import re
from types import SimpleNamespace

import pytest

from utils.caption_generator import _ASS_STYLE, generate_ass_from_scenes
from utils.video_pipeline import parse_script, strip_script_labels

MARKED_SCRIPT = (
    "[HOOK]\nStop scrolling.\n\n"
    "[BODY]\nDo this chair test every day for a month.\n\n"
    "[CTA]\nFollow for more tests."
)
CLEAN_SCRIPT = (
    "Stop scrolling. Do this chair test every day for a month. "
    "Follow for more tests."
)
LABELS = ("[HOOK]", "[BODY]", "[CTA]", "[hook]", "[body]", "[cta]")


def _scene(idx, text, start=0.0, end=5.0):
    return SimpleNamespace(
        idx=idx, subtitle=text, source_text=text,
        role_label="body", start=start, end=end,
    )


def _style_line(ass_text: str) -> str:
    for line in ass_text.splitlines():
        if line.startswith("Style: Default,"):
            return line
    raise AssertionError("no Style: Default line in generated ASS")


# ── the strip helper ──────────────────────────────────────────────────────

def test_strip_script_labels_removes_markers():
    stripped = strip_script_labels(MARKED_SCRIPT)
    for label in LABELS:
        assert label not in stripped
        assert label.lower() not in stripped
    assert "Stop scrolling." in stripped
    assert "Do this chair test every day for a month." in stripped
    assert "Follow for more tests." in stripped


def test_strip_script_labels_handles_inline_and_mixed_case():
    text = "Start [HOOK] with the hook, [body] then the middle, end [CtA] now."
    stripped = strip_script_labels(text)
    assert "[HOOK]" not in stripped
    assert "[body]" not in stripped
    assert "[CtA]" not in stripped
    assert "Start" in stripped and "with the hook" in stripped


def test_strip_script_labels_leaves_plain_text_untouched():
    # Ordinary words (hook/body/cta) and other bracketed text are NOT
    # labels and must survive the strip byte-for-byte.
    text = "Hook the chair and check your body. The cta is [not a label]."
    assert strip_script_labels(text) == text
    assert strip_script_labels("") == ""
    assert strip_script_labels(None) == ""


def test_parse_script_returns_label_free_parts():
    parts = parse_script(MARKED_SCRIPT)
    for part in (parts.hook, parts.body, parts.cta):
        for label in ("[HOOK]", "[BODY]", "[CTA]"):
            assert label not in part
    assert parts.hook == "Stop scrolling."
    assert parts.body == "Do this chair test every day for a month."
    assert parts.cta == "Follow for more tests."


# ── MarginV ───────────────────────────────────────────────────────────────

def test_ass_style_margin_v_is_500():
    # The ASS style is the single source for caption placement; 460 put
    # captions under YouTube's bottom UI, 500 clears it.
    assert "460," not in _ASS_STYLE
    assert "30,30,500,1" in _ASS_STYLE


def test_generated_ass_style_line_has_margin_v_500():
    ass = generate_ass_from_scenes(
        [_scene(1, "Stop scrolling. Do this test.", 0.0, 5.0)],
        audio_path=None,
    )
    assert "30,30,500,1" in _style_line(ass)


# ── captions ──────────────────────────────────────────────────────────────

def _plain_caption_text(ass_text: str) -> str:
    """ASS Dialogue lines carry karaoke tags ({\\kf..}) between words and
    split phrases across lines — extract each line's text (after the
    `,,` field separator), strip tags, and join, so assertions read the
    spoken words, not the markup or the timing prefixes."""
    words = []
    for line in ass_text.splitlines():
        # Note: the first Dialogue line is indented in the generated file.
        if not line.strip().startswith("Dialogue:"):
            continue
        text = line.split(",,")[-1]
        text = re.sub(r"\{[^}]*\}", " ", text)
        words.append(text.strip())
    return re.sub(r"\s+", " ", " ".join(words))


def test_generate_ass_from_scenes_strips_labels():
    """Even if a scene's text still carries markers, the generated
    captions must not contain them (last gate before ASS output)."""
    ass = generate_ass_from_scenes(
        [_scene(1, "[HOOK] Stop scrolling. [BODY] Do this test. [CTA] Follow.", 0.0, 5.0)],
        audio_path=None,
    )
    for label in ("[HOOK]", "[BODY]", "[CTA]"):
        assert label not in ass
    plain = _plain_caption_text(ass)
    assert "STOP SCROLLING. DO THIS TEST. FOLLOW." in plain


def test_ass_output_identical_with_and_without_labels():
    """Stripping labels must not change caption TIMING: the same spoken
    words, with or without markers, produce identical Dialogue lines
    (same start/end). Real Whisper timestamps are untouched by the fix
    (no timing code changed); the fallback estimator sees the same
    word list either way."""
    marked = generate_ass_from_scenes(
        [_scene(1, "[HOOK] Stop scrolling. [BODY] Do this test. [CTA] Follow.", 0.0, 5.0)],
        audio_path=None,
    )
    clean = generate_ass_from_scenes(
        [_scene(1, "Stop scrolling. Do this test. Follow.", 0.0, 5.0)],
        audio_path=None,
    )
    marked_dialogue = [ln for ln in marked.splitlines() if ln.startswith("Dialogue:")]
    clean_dialogue = [ln for ln in clean.splitlines() if ln.startswith("Dialogue:")]
    assert marked_dialogue, "no Dialogue lines generated"
    assert marked_dialogue == clean_dialogue


# ── TTS wiring ────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_batch_worker_tts_text_has_no_labels(tmp_path, monkeypatch):
    """Behavioural proof for the batch background worker: with a marked
    script, the text handed to generate_voice must contain no labels.
    The mocked voice raises after capturing the call, so the worker
    aborts before any render — the capture is the assertion."""
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.orm import sessionmaker

    import routes.generate as gen_mod
    from database import Base
    from routes.generate import GenerateVideoRequest, _generate_single_video_background

    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "0")
    db_path = tmp_path / "caption.db"
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_path}",
        connect_args={"check_same_thread": False},
    )
    session_factory = sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async def override_session():
        async with session_factory() as session:
            yield session

    monkeypatch.setattr(gen_mod, "AsyncSessionLocal", session_factory)
    captured = {}

    def fake_voice(req):
        captured["text"] = req.text
        raise RuntimeError("stop here — capture only, no real TTS")

    monkeypatch.setattr(gen_mod, "generate_voice", fake_voice)
    request = GenerateVideoRequest(
        full_script=MARKED_SCRIPT,
        hook="Stop scrolling.",
        body="Do this chair test every day for a month.",
        cta="Follow for more tests.",
        duration_seconds=15,
        scene_mode="stock",
    )
    await _generate_single_video_background("batch_caption_test", request, 1)
    await engine.dispose()

    assert captured, "generate_voice was never called"
    for label in ("[HOOK]", "[BODY]", "[CTA]"):
        assert label not in captured["text"], captured["text"]
    assert "Stop scrolling." in captured["text"]
    assert "Do this chair test every day for a month." in captured["text"]


def test_approved_preview_worker_uses_stripped_script():
    """The approved-preview worker builds its narration text from the raw
    preview script at one assignment; that assignment must pass through
    strip_script_labels (the worker itself is too heavy to execute
    cheaply — its TTS/caption/beats/SEO inputs all derive from this one
    variable, so the strip at the assignment covers them all)."""
    import re as _re
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1] / "routes" / "generate.py").read_text()
    # The stock-path assignment wraps the raw preview script in the strip
    # helper: script_text = strip_script_labels((script or "").strip() ...)
    match = _re.search(
        r"script_text = strip_script_labels\(\s*\(script or \"\"\)\.strip\(\)",
        source,
    )
    assert match, "approved-preview script_text assignment is not wrapped in strip_script_labels"
    window = source[match.end(): match.end() + 400]
    assert '" ".join(' in window, window
