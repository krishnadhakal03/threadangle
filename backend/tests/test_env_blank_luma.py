"""Regression tests for #157: blank luma/int env values must be treated as unset."""
import re
from pathlib import Path

import pytest

from utils import video_pipeline as vp


@pytest.mark.parametrize("env_name,default", [
    ("STOCK_MIN_LUMA", "26"),
    ("THUMBNAIL_MIN_LUMA", "24"),
    ("VIDEO_DARK_SCENE_LUMA", "28"),
])
@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_luma_env_falls_back_to_default(monkeypatch, env_name, default, blank):
    monkeypatch.setenv(env_name, blank)
    assert vp._env_float(env_name, default) == float(default)


def test_blank_stock_min_luma_is_treated_as_unset(monkeypatch):
    """#157: STOCK_MIN_LUMA='' must behave exactly like unset."""
    monkeypatch.setenv("STOCK_MIN_LUMA", "")
    blank = vp._env_float("STOCK_MIN_LUMA", "26")
    monkeypatch.delenv("STOCK_MIN_LUMA")
    assert blank == vp._env_float("STOCK_MIN_LUMA", "26") == 26.0
    # A clip with luma above the default floor is accepted, not rejected via ValueError.
    assert 40.0 >= blank


def test_set_env_values_still_honoured(monkeypatch):
    monkeypatch.setenv("STOCK_MIN_LUMA", "40.5")
    monkeypatch.setenv("SCENE_RELEVANCE_MIN_OVERLAP", "3")
    assert vp._env_float("STOCK_MIN_LUMA", "26") == 40.5
    assert vp._env_int("SCENE_RELEVANCE_MIN_OVERLAP", "0") == 3


def test_blank_int_env_falls_back(monkeypatch):
    monkeypatch.setenv("RUNWAYML_MAX_SCENES", "")
    assert vp._env_int("RUNWAYML_MAX_SCENES", "2") == 2


def test_no_bare_numeric_env_reads_remain():
    src = Path(vp.__file__).read_text(encoding="utf-8")
    assert not re.search(r"\b(?:float|int)\(os\.getenv\(", src)


def test_env_example_stock_min_luma_not_blank():
    text = (Path(vp.__file__).resolve().parents[1] / ".env.example").read_text(encoding="utf-8")
    m = re.search(r"^STOCK_MIN_LUMA=(.*)$", text, re.M)
    assert m and m.group(1).strip() == "26"
