"""Gate 1 — model registry tests (Phase 3).

The registry is the §5 manifest in machine-readable form. On this VM
no model file exists (all paths are laptop paths) and torch is not
installed, so every model reports installed: False — and a tier that
requires one is refused with the approved download command named.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault(
    "ENCRYPTION_KEY", "vCFWJC-V0zOgUtPquz3O33TOzSmZB7A-V4I5qHWEM8o="
)

from utils.model_registry import (  # noqa: E402
    ModelNotInstalledError,
    ModelRegistry,
    RegistryError,
    downloads_allowed,
    get_registry,
    reset_registry_for_tests,
)


@pytest.fixture(autouse=True)
def _reset():
    reset_registry_for_tests()
    yield
    reset_registry_for_tests()


def test_manifest_loads_all_eight_models():
    """The shipped manifest mirrors plan §5: M1–M8, one record each."""
    registry = ModelRegistry()
    models = registry.list_models()
    ids = {m.id for m in models}
    assert ids == {
        "faster-whisper-small",
        "faster-whisper-base",
        "sdxl-base-1.0",
        "realesrgan-x4plus",
        "kokoro-82m",
        "wan-2.1-t2v-1.3b",
        "torch-cu128",
        "diffusers-stack",
    }
    sdxl = registry.get_model("sdxl-base-1.0")
    assert sdxl.version == "stabilityai/stable-diffusion-xl-base-1.0"
    assert sdxl.license == "CreativeML Open RAIL++-M"
    assert sdxl.size_mb == 7099
    assert sdxl.gate == "Gate 5"
    wan = registry.get_model("wan-2.1-t2v-1.3b")
    assert wan.size_mb == 18022
    assert wan.vram_mb == 8389  # 8.19 GB claim, over the 7168 cap (documented exception)


def test_absent_model_reports_installed_false_on_this_vm():
    """No laptop model path exists here; torch is not installed either."""
    registry = ModelRegistry()
    for model in registry.list_models():
        assert model.installed is False, f"{model.id} must be absent on this VM"
        assert model.install_detail, f"{model.id} must say why it is absent"


def test_require_model_refuses_with_download_command_named():
    """An absent model refuses loudly, naming the approved download."""
    registry = ModelRegistry()
    with pytest.raises(ModelNotInstalledError) as excinfo:
        registry.require_model("sdxl-base-1.0")
    message = str(excinfo.value)
    assert "sdxl-base-1.0" in message
    assert "not installed" in message
    assert "stabilityai/stable-diffusion-xl-base-1.0" in message
    assert "huggingface-cli download" in message


def test_require_unknown_model_refuses():
    registry = ModelRegistry()
    with pytest.raises(ModelNotInstalledError, match="unknown model"):
        registry.require_model("does-not-exist")


def test_present_file_counts_as_installed(tmp_path):
    """A model file that exists on disk reports installed: True."""
    weights = tmp_path / "sd_xl_base_1.0.safetensors"
    weights.write_bytes(b"fake-weights")
    manifest = tmp_path / "models.local.yaml"
    manifest.write_text(
        "models:\n"
        "  - id: sdxl-base-1.0\n"
        "    version: test\n"
        "    purpose: test\n"
        "    license: test\n"
        "    size_mb: 7099\n"
        "    vram_mb: 5632\n"
        "    ram_mb: 0\n"
        "    typical_time_s: 60\n"
        "    quality_notes: test\n"
        f"    local_path: '{weights}'\n"
        "    install_check: file\n"
        "    import_name: ''\n"
        "    download_command: 'test-download'\n"
        "    gate: Gate 5\n",
        encoding="utf-8",
    )
    registry = ModelRegistry(manifest)
    record = registry.require_model("sdxl-base-1.0")  # must not raise
    assert record.installed is True


def test_present_directory_with_files_counts_as_installed(tmp_path):
    """A model dir containing files reports installed: True; empty: False."""
    model_dir = tmp_path / "whisper-small"
    model_dir.mkdir()
    manifest = tmp_path / "models.local.yaml"
    manifest.write_text(
        "models:\n"
        "  - id: faster-whisper-small\n"
        "    version: test\n"
        "    size_mb: 486\n"
        "    vram_mb: 1024\n"
        "    ram_mb: 0\n"
        "    typical_time_s: 30\n"
        f"    local_path: '{model_dir}'\n"
        "    install_check: dir\n"
        "    download_command: 'test-download'\n",
        encoding="utf-8",
    )
    registry = ModelRegistry(manifest)
    assert registry.is_installed("faster-whisper-small") is False
    (model_dir / "model.bin").write_bytes(b"fake")
    registry.refresh()
    assert registry.is_installed("faster-whisper-small") is True


def test_realesrgan_not_adopted_until_bar_passes():
    """Gate 6: the Real-ESRGAN tier is registered but NOT adopted —
    the phone side-by-side bar is laptop-only and its decision is
    still PENDING, so nothing may wire it into the live path."""
    registry = ModelRegistry()
    record = registry.get_model("realesrgan-x4plus")
    assert record is not None
    assert record.gate == "Gate 6"
    assert record.adopted is False
    assert record.size_mb == 67
    assert "RealESRGAN_x4plus.pth" in record.download_command


def test_landed_tiers_are_adopted():
    """Gates whose conditions already passed are adopted: SDXL
    (Gate 5, LANDED) and faster-whisper (Gate 3)."""
    registry = ModelRegistry()
    assert registry.get_model("sdxl-base-1.0").adopted is True
    assert registry.get_model("faster-whisper-small").adopted is True
    assert registry.get_model("faster-whisper-base").adopted is True


def test_conditional_tiers_stay_unadopted():
    """Kokoro (Gate 7 blind comparison) and Wan (Gate 8) have not
    run yet — adopted stays False."""
    registry = ModelRegistry()
    assert registry.get_model("kokoro-82m").adopted is False
    assert registry.get_model("wan-2.1-t2v-1.3b").adopted is False


def test_adopted_defaults_false_when_absent(tmp_path):
    """A manifest record with no `adopted` line defaults to False —
    adoption is opt-in, never assumed."""
    manifest = tmp_path / "models.local.yaml"
    manifest.write_text(
        "models:\n"
        "  - id: sdxl-base-1.0\n"
        "    version: test\n"
        "    size_mb: 7099\n"
        "    vram_mb: 5632\n"
        "    ram_mb: 0\n"
        "    typical_time_s: 60\n"
        "    local_path: '/nonexistent/sdxl.safetensors'\n"
        "    install_check: file\n"
        "    download_command: 'test-download'\n"
        "    gate: Gate 5\n",
        encoding="utf-8",
    )
    registry = ModelRegistry(manifest)
    assert registry.get_model("sdxl-base-1.0").adopted is False
    assert registry.get_model("sdxl-base-1.0").to_dict()["adopted"] is False


def test_fallback_parser_reads_adopted(tmp_path, monkeypatch):
    """Without PyYAML the fallback parser reads the shipped
    manifest's `adopted` flags identically (Gate 6 stays False)."""
    import builtins

    real_import = builtins.__import__

    def _no_yaml(name, *args, **kwargs):
        if name == "yaml":
            raise ImportError("no yaml in this test")
        return real_import(name, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(builtins, "__import__", _no_yaml)
        registry = ModelRegistry()
    assert registry.get_model("realesrgan-x4plus").adopted is False
    assert registry.get_model("sdxl-base-1.0").adopted is True


def test_missing_manifest_raises_registry_error(tmp_path):
    with pytest.raises(RegistryError, match="not found"):
        ModelRegistry(tmp_path / "nope.yaml")


def test_downloads_off_by_default(monkeypatch):
    """LOCAL_MODEL_ALLOW_DOWNLOAD defaults to 0 (no silent downloads)."""
    monkeypatch.delenv("LOCAL_MODEL_ALLOW_DOWNLOAD", raising=False)
    assert downloads_allowed() is False
    monkeypatch.setenv("LOCAL_MODEL_ALLOW_DOWNLOAD", "1")
    assert downloads_allowed() is True


def test_simple_yaml_fallback_parser_matches_pyyaml(tmp_path, monkeypatch):
    """Without PyYAML the fallback parser reads the same flat manifest."""
    manifest = tmp_path / "models.local.yaml"
    manifest.write_text(
        "models:\n"
        "  - id: kokoro-82m\n"
        "    version: hexgrad/Kokoro-82M\n"
        "    purpose: Local TTS\n"
        "    license: Apache-2.0\n"
        "    size_mb: 327\n"
        "    vram_mb: 512\n"
        "    ram_mb: 0\n"
        "    typical_time_s: 5\n"
        "    quality_notes: 'only on a blind win'\n"
        "    local_path: 'C:\\AI\\models\\kokoro\\kokoro-v1_0.pth'\n"
        "    install_check: file\n"
        "    download_command: 'huggingface-cli download hexgrad/Kokoro-82M'\n"
        "    gate: Gate 7\n",
        encoding="utf-8",
    )
    import builtins

    real_import = builtins.__import__

    def _no_yaml(name, *args, **kwargs):
        if name == "yaml":
            raise ImportError("no yaml in this test")
        return real_import(name, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(builtins, "__import__", _no_yaml)
        registry = ModelRegistry(manifest)
    record = registry.get_model("kokoro-82m")
    assert record is not None
    assert record.version == "hexgrad/Kokoro-82M"
    assert record.size_mb == 327
    assert record.quality_notes == "only on a blind win"
    assert record.installed is False
