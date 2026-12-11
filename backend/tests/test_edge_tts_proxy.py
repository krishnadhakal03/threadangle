"""#163 — Edge TTS routes through the egress proxy; safe loud errors.

Communicate is mocked: no live call to speech.platform.bing.com.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import ModuleType

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from utils import edge_tts as et  # noqa: E402

SECRET_PROXY = "http://user:s3cretpw@proxy.example:3128"

ENV_VARS = [
    "EDGE_TTS_PROXY", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy",
    "HTTP_PROXY", "http_proxy", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE",
    "EDGE_TTS_CONNECT_TIMEOUT_S", "EDGE_TTS_RECEIVE_TIMEOUT_S",
]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def _install_fake(monkeypatch, *, fail=None, size=4096, seen=None):
    seen = seen if seen is not None else {}

    class FakeCommunicate:
        def __init__(self, text, voice, **kwargs):
            seen["kwargs"] = kwargs
            import certifi

            seen["certifi_during_init"] = certifi.where()

        async def save(self, path):
            import certifi

            seen["certifi_during_save"] = certifi.where()
            if fail:
                raise fail
            Path(path).write_bytes(b"0" * size)

    mod = ModuleType("edge_tts")
    mod.Communicate = FakeCommunicate
    monkeypatch.setitem(sys.modules, "edge_tts", mod)
    return seen


def _run(tmp_path):
    return asyncio.run(et._generate("hello", str(tmp_path / "o.mp3"), "v"))


def test_proxy_resolved_from_env_and_passed(monkeypatch, tmp_path):
    seen = _install_fake(monkeypatch)
    monkeypatch.setenv("http_proxy", "http://low:1")
    monkeypatch.setenv("HTTPS_PROXY", SECRET_PROXY)
    _run(tmp_path)
    assert seen["kwargs"]["proxy"] == SECRET_PROXY


def test_edge_override_wins(monkeypatch, tmp_path):
    seen = _install_fake(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", SECRET_PROXY)
    monkeypatch.setenv("EDGE_TTS_PROXY", "http://override:9")
    _run(tmp_path)
    assert seen["kwargs"]["proxy"] == "http://override:9"


def test_no_proxy_env_passes_none(monkeypatch, tmp_path):
    seen = _install_fake(monkeypatch)
    _run(tmp_path)
    assert seen["kwargs"]["proxy"] is None


def test_timeouts_default_and_env_override(monkeypatch, tmp_path):
    seen = _install_fake(monkeypatch)
    _run(tmp_path)
    assert seen["kwargs"]["connect_timeout"] == 10
    assert seen["kwargs"]["receive_timeout"] == 30
    monkeypatch.setenv("EDGE_TTS_CONNECT_TIMEOUT_S", "3")
    monkeypatch.setenv("EDGE_TTS_RECEIVE_TIMEOUT_S", "7")
    _run(tmp_path)
    assert seen["kwargs"]["connect_timeout"] == 3
    assert seen["kwargs"]["receive_timeout"] == 7


def test_ca_patch_applied_and_restored_on_success(monkeypatch, tmp_path):
    import certifi

    bundle = tmp_path / "ca.pem"
    bundle.write_text("x")
    monkeypatch.setenv("SSL_CERT_FILE", str(bundle))
    original = certifi.where
    seen = _install_fake(monkeypatch)
    _run(tmp_path)
    assert seen["certifi_during_init"] == str(bundle)
    assert seen["certifi_during_save"] == str(bundle)
    assert certifi.where is original


def test_ca_patch_restored_on_failure(monkeypatch, tmp_path):
    import certifi

    bundle = tmp_path / "ca.pem"
    bundle.write_text("x")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(bundle))
    original = certifi.where
    _install_fake(monkeypatch, fail=OSError("boom"))
    with pytest.raises(RuntimeError):
        _run(tmp_path)
    assert certifi.where is original


def test_no_ca_patch_without_existing_bundle(monkeypatch, tmp_path):
    import certifi

    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "missing.pem"))
    original = certifi.where
    seen = _install_fake(monkeypatch)
    _run(tmp_path)
    assert seen["certifi_during_save"] == original()
    assert certifi.where is original


def test_error_names_mode_and_route_without_credentials(monkeypatch, tmp_path):
    monkeypatch.setenv("HTTPS_PROXY", SECRET_PROXY)
    _install_fake(
        monkeypatch, fail=ConnectionError(f"cannot reach {SECRET_PROXY}")
    )
    with pytest.raises(RuntimeError) as exc:
        _run(tmp_path)
    msg = str(exc.value)
    assert "ConnectionError" in msg
    assert "proxy.example:3128" in msg
    assert "s3cretpw" not in msg and "user:" not in msg
    assert exc.value.__cause__ is None
    assert "s3cretpw" not in repr(exc.value.__context__ or "")


def test_error_without_proxy_says_no_proxy(monkeypatch, tmp_path):
    _install_fake(monkeypatch, fail=OSError("x"))
    with pytest.raises(RuntimeError, match="no proxy"):
        _run(tmp_path)


def test_empty_file_still_raises(monkeypatch, tmp_path):
    _install_fake(monkeypatch, size=10)
    with pytest.raises(RuntimeError, match="empty file"):
        _run(tmp_path)
