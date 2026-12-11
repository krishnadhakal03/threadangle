"""#163 + Dec 11 2026 — Edge TTS over websockets transport.

The websockets library is faked: no live call to
speech.platform.bing.com. edge-tts protocol helpers run for real.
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
VOICE = "en-US-RogerNeural"

ENV_VARS = [
    "EDGE_TTS_PROXY", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy",
    "HTTP_PROXY", "http_proxy", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE",
    "EDGE_TTS_CONNECT_TIMEOUT_S", "EDGE_TTS_RECEIVE_TIMEOUT_S",
]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def _audio_frame(payload: bytes) -> bytes:
    headers = b"X-RequestId:abc\r\nPath:audio\r\nContent-Type:audio/mpeg"
    return (2 + len(headers)).to_bytes(2, "big") + headers + b"\r\n" + payload


TURN_END = "X-RequestId:abc\r\nPath:turn.end\r\n\r\n{}"


def _install_fake(monkeypatch, *, fail=None, payload=b"0" * 4096, seen=None):
    seen = seen if seen is not None else {}
    seen.setdefault("sent", [])
    seen.setdefault("connects", 0)

    class FakeWebSocket:
        async def __aenter__(self):
            seen["connects"] += 1
            if fail:
                raise fail
            self._messages = [_audio_frame(payload), TURN_END]
            return self

        async def __aexit__(self, *exc):
            return False

        async def send(self, message):
            seen["sent"].append(message)

        async def recv(self):
            return self._messages.pop(0)

    def fake_connect(url, **kwargs):
        seen["url"] = url
        seen["kwargs"] = kwargs
        return FakeWebSocket()

    mod = ModuleType("websockets")
    mod.connect = fake_connect
    monkeypatch.setitem(sys.modules, "websockets", mod)
    return seen


def _run(tmp_path, text="hello world"):
    return asyncio.run(et._generate(text, str(tmp_path / "o.mp3"), VOICE))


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
    assert seen["kwargs"]["open_timeout"] == 60
    monkeypatch.setenv("EDGE_TTS_CONNECT_TIMEOUT_S", "3")
    _run(tmp_path)
    assert seen["kwargs"]["open_timeout"] == 3


def test_no_duplicate_websocket_version_header(monkeypatch, tmp_path):
    # Microsoft 400s when Sec-WebSocket-Version appears twice; the
    # websockets library adds its own, so ours must not carry it.
    seen = _install_fake(monkeypatch)
    _run(tmp_path)
    names = [name.lower() for name in seen["kwargs"]["additional_headers"]]
    assert "sec-websocket-version" not in names
    assert "origin" in names


def test_config_and_ssml_sent_audio_written(monkeypatch, tmp_path):
    seen = _install_fake(monkeypatch, payload=b"a" * 2048)
    out = _run(tmp_path, text="stand on one leg")
    assert Path(out).read_bytes() == b"a" * 2048
    assert "Path:speech.config" in seen["sent"][0]
    assert "Path:ssml" in seen["sent"][1]
    assert "stand on one leg" in seen["sent"][1]
    assert "RogerNeural" in seen["sent"][1]
    assert "Sec-MS-GEC=" in seen["url"]


def test_rate_reaches_ssml(monkeypatch, tmp_path):
    seen = _install_fake(monkeypatch)
    asyncio.run(
        et._generate("hello", str(tmp_path / "o.mp3"), VOICE, rate="+8%")
    )
    assert "rate='+8%'" in seen["sent"][1]


def test_ca_bundle_builds_ssl_context(monkeypatch, tmp_path):
    import ssl

    bundle = tmp_path / "ca.pem"
    # A real CA bundle so create_default_context accepts it.
    import certifi

    bundle.write_text(Path(certifi.where()).read_text())
    monkeypatch.setenv("SSL_CERT_FILE", str(bundle))
    seen = _install_fake(monkeypatch)
    _run(tmp_path)
    assert isinstance(seen["kwargs"]["ssl"], ssl.SSLContext)


def test_no_ssl_context_without_existing_bundle(monkeypatch, tmp_path):
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "missing.pem"))
    seen = _install_fake(monkeypatch)
    _run(tmp_path)
    assert seen["kwargs"]["ssl"] is None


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


def test_empty_audio_still_raises(monkeypatch, tmp_path):
    _install_fake(monkeypatch, payload=b"0" * 10)
    with pytest.raises(RuntimeError, match="empty file"):
        _run(tmp_path)


def test_bad_voice_fails_loudly_before_network(monkeypatch, tmp_path):
    seen = _install_fake(monkeypatch)
    with pytest.raises(ValueError):
        asyncio.run(et._generate("hello", str(tmp_path / "o.mp3"), "not a voice"))
    assert seen["connects"] == 0


def test_timeout_retries_once_then_succeeds(monkeypatch, tmp_path):
    """First connect times out (approval gate), retry delivers audio."""
    seen = {"sent": [], "connects": 0}

    class FlakyWebSocket:
        async def __aenter__(self):
            seen["connects"] += 1
            if seen["connects"] == 1:
                raise TimeoutError()
            self._messages = [_audio_frame(b"0" * 4096), TURN_END]
            return self

        async def __aexit__(self, *exc):
            return False

        async def send(self, message):
            seen["sent"].append(message)

        async def recv(self):
            return self._messages.pop(0)

    mod = ModuleType("websockets")
    mod.connect = lambda url, **kwargs: FlakyWebSocket()
    monkeypatch.setitem(sys.modules, "websockets", mod)
    out = _run(tmp_path)
    assert seen["connects"] == 2
    assert Path(out).stat().st_size == 4096


def test_timeout_twice_fails_loudly(monkeypatch, tmp_path):
    seen = _install_fake(monkeypatch, fail=TimeoutError())
    with pytest.raises(RuntimeError, match="TimeoutError"):
        _run(tmp_path)
    assert seen["connects"] == 2
