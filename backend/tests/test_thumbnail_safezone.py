"""Issue #144 — Shorts safe-zone check for thumbnails + form plumbing."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from utils.quality_evaluator import evaluate_creative  # noqa: E402
from utils.thumbnail import compose_safezone_thumbnail, generate_free_thumbnail  # noqa: E402
from utils.thumbnail_safezone import bbox_violations, check_thumbnail_safezone  # noqa: E402

FIX = Path(__file__).parent / "fixtures" / "thumbnails"
AI_THUMB = FIX / "ai_thumbnail.webp"
REAL_THUMB = FIX / "real_frame_thumbnail.jpg"


# ── rule ─────────────────────────────────────────────────────────────────────
def test_text_inside_band_passes():
    assert bbox_violations([(460, 100, 820, 620)]) == []


@pytest.mark.parametrize("box", [(400, 200, 700, 400), (500, 200, 900, 400)])
def test_text_crossing_band_sides_fails(box):
    assert any("center band" in v for v in bbox_violations([box]))


@pytest.mark.parametrize("box", [(500, 60, 700, 300), (500, 300, 700, 650)])
def test_text_within_90px_of_top_or_bottom_fails(box):
    assert any("top/bottom" in v for v in bbox_violations([box]))


# ── fixtures ─────────────────────────────────────────────────────────────────
def test_ai_thumbnail_fixture_fails(tmp_path):
    res = check_thumbnail_safezone(AI_THUMB, preview_dir=tmp_path)
    assert res["passed"] is False
    assert res["checks"]["center_band"] is False
    assert res["checks"]["crop_9x16"] is False
    assert (tmp_path / "thumb_916.jpg").exists() and (tmp_path / "thumb_overscan.jpg").exists()


def test_real_frame_fixture_passes():
    res = check_thumbnail_safezone(REAL_THUMB)
    assert res["text_found"] is True
    assert res["passed"] is True, res["violations"]
    assert all(res["checks"].values())


def test_composer_output_passes_and_uses_given_text(tmp_path):
    from PIL import Image

    frame = tmp_path / "frame.jpg"
    Image.new("RGB", (1080, 1920), (120, 130, 140)).save(frame)
    out = compose_safezone_thumbnail(frame, "Quantum coffee myth busted today", tmp_path / "t.jpg")
    assert Image.open(out).size == (1280, 720)
    res = check_thumbnail_safezone(out)
    assert res["text_found"] and res["passed"], res["violations"]


def test_legacy_free_composer_still_works():
    res = generate_free_thumbnail("Safezone legacy check topic", "general")
    assert Path(res["thumbnail_path"]).exists() and res["provider"] == "free"
    Path(res["thumbnail_path"]).unlink()


# ── QA ───────────────────────────────────────────────────────────────────────
def test_qa_c9_flags_ai_thumbnail_and_passes_real_frame():
    bad = {c["id"]: c for c in evaluate_creative(thumbnail_path=str(AI_THUMB))}
    good = {c["id"]: c for c in evaluate_creative(thumbnail_path=str(REAL_THUMB))}
    assert bad["C9"]["status"] == "flag" and "safe-zone" in bad["C9"]["detail"]
    assert good["C9"]["status"] == "pass"


def test_qa_without_thumbnail_has_no_c9():
    assert "C9" not in {c["id"] for c in evaluate_creative()}


# ── form → composer plumbing ────────────────────────────────────────────────
def test_request_model_layout_default_and_validation():
    from pydantic import ValidationError
    from routes.generate import RegenerateThumbnailRequest

    assert RegenerateThumbnailRequest(video_id=1, thumbnail_text="x").layout == "portrait"
    assert RegenerateThumbnailRequest(video_id=1, thumbnail_text="x", layout="shorts_safe").layout == "shorts_safe"
    with pytest.raises(ValidationError):
        RegenerateThumbnailRequest(video_id=1, thumbnail_text="x", layout="bogus")


def test_form_thumbnail_text_reaches_composer(monkeypatch):
    import routes.generate as gen
    import utils.thumbnail as thumb

    root = Path(gen.__file__).resolve().parents[1] / "generated_videos"
    root.mkdir(exist_ok=True)
    video = root / "ta144_plumbing.mp4"
    video.write_bytes(b"")
    seen = {}

    def fake_compose(frame, text, out):
        seen["text"] = text
        return str(out)

    monkeypatch.setattr(thumb, "extract_video_frame", lambda v, o: o)
    monkeypatch.setattr(thumb, "compose_safezone_thumbnail", fake_compose)
    import utils.thumbnail_safezone as sz
    monkeypatch.setattr(sz, "check_thumbnail_safezone", lambda p: {"passed": True, "violations": []})

    generation = SimpleNamespace(id=7, video_file="ta144_plumbing.mp4", video_thumbnail=None, thumbnail_text=None)

    class FakeDB:
        async def execute(self, *_a, **_k):
            return SimpleNamespace(scalar_one_or_none=lambda: generation)

        async def commit(self):
            pass

    req = gen.RegenerateThumbnailRequest(video_id=7, thumbnail_text="MY OWN HOOK", layout="shorts_safe")
    try:
        out = asyncio.run(gen.regenerate_thumbnail(req, current_user=SimpleNamespace(id=1), db=FakeDB()))
    finally:
        video.unlink(missing_ok=True)
    assert seen["text"] == "MY OWN HOOK"
    assert generation.thumbnail_text == "MY OWN HOOK"
    assert out["safe_zone"]["passed"] is True
