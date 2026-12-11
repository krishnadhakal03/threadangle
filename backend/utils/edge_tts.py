"""
Free high-quality TTS via Microsoft Edge's read-aloud service (edge-tts).

No API key, no credits, near-human neural voices. Used as the FIRST free
option in the voice fallback chain — ahead of gTTS (robotic) and pyttsx3
(requires espeak on the server).
"""
from __future__ import annotations

import asyncio
import os

# Override with EDGE_TTS_VOICE. Good narrators:
#   en-US-GuyNeural / en-US-AriaNeural / en-GB-RyanNeural / en-AU-NatashaNeural
DEFAULT_VOICE = os.getenv("EDGE_TTS_VOICE", "en-US-GuyNeural")


def generate_edge_tts_sync(
    text: str,
    out_path: str,
    voice: str | None = None,
    rate: str | None = None,
) -> str:
    """Synchronous wrapper — safe to call from sync FastAPI handlers.

    L2 fix: ``asyncio.run()`` raises when the caller already runs an
    event loop (the render worker does), which used to fail Edge TTS
    on every render and silently fall back to gTTS. When a loop is
    running, run the coroutine on a dedicated thread with its own
    loop instead.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_generate(text, out_path, voice or DEFAULT_VOICE, rate))

    import threading

    result: dict = {}

    def _run() -> None:
        try:
            result["path"] = asyncio.run(
                _generate(text, out_path, voice or DEFAULT_VOICE, rate)
            )
        except Exception as exc:  # noqa: BLE001 — re-raised on the caller
            result["error"] = exc

    worker = threading.Thread(target=_run, daemon=True)
    worker.start()
    worker.join()
    if "error" in result:
        raise result["error"]
    return result["path"]


_PROXY_ENV_ORDER = (
    "EDGE_TTS_PROXY",
    "HTTPS_PROXY",
    "https_proxy",
    "ALL_PROXY",
    "all_proxy",
    "HTTP_PROXY",
    "http_proxy",
)


def _resolve_proxy() -> str | None:
    """Proxy URL from the environment, or None (direct connection).

    edge-tts passes ``proxy=None`` to aiohttp explicitly, which
    overrides ``trust_env`` — env proxy vars are otherwise ignored.
    The URL may contain credentials: never log or raise it.
    """
    for name in _PROXY_ENV_ORDER:
        value = (os.environ.get(name) or "").strip()
        if value:
            return value
    return None


def _safe_proxy_label(proxy: str | None) -> str:
    """``host:port`` of the proxy with NO userinfo, for error text."""
    if not proxy:
        return "no proxy"
    try:
        from urllib.parse import urlsplit

        parts = urlsplit(proxy if "://" in proxy else f"//{proxy}")
        host = parts.hostname or "unknown-host"
        return f"proxy {host}:{parts.port}" if parts.port else f"proxy {host}"
    except Exception:  # noqa: BLE001
        return "proxy (address withheld)"


def _env_ca_bundle() -> str | None:
    for name in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE"):
        path = (os.environ.get(name) or "").strip()
        if path and os.path.isfile(path):
            return path
    return None


def _env_int(name: str, default: int) -> int:
    try:
        value = int(os.environ.get(name, "") or default)
    except ValueError:
        return default
    return value if value > 0 else default


async def _generate(
    text: str, out_path: str, voice: str, rate: str | None = None
) -> str:
    try:
        from edge_tts import Communicate
    except ImportError as exc:
        raise RuntimeError(
            "edge-tts is not installed (pip install edge-tts)"
        ) from exc

    proxy = _resolve_proxy()
    connect_timeout = _env_int("EDGE_TTS_CONNECT_TIMEOUT_S", 10)
    receive_timeout = _env_int("EDGE_TTS_RECEIVE_TIMEOUT_S", 30)
    route = _safe_proxy_label(proxy)

    # edge-tts hardcodes ssl.create_default_context(cafile=certifi.where())
    # and passes it to ws_connect, overriding any connector SSL context.
    # An egress proxy that re-signs TLS uses a CA that is not in
    # certifi's bundle, so point certifi.where at the env bundle for the
    # duration of the call (verification stays ON), then restore it.
    bundle = _env_ca_bundle()
    certifi_mod = None
    original_where = None
    if bundle:
        import certifi as certifi_mod

        original_where = certifi_mod.where
        certifi_mod.where = lambda: bundle
    # Capture only the exception CLASS name, then raise AFTER the
    # except block: aiohttp errors can embed the proxy URL (with
    # credentials) in their message, and `raise ... from None` still
    # leaves the original on __context__. Raising outside the handler
    # means no chain anywhere carries the secret.
    failure: str | None = None
    try:
        extra = {"rate": rate} if rate else {}
        communicate = Communicate(
            text,
            voice,
            **extra,
            proxy=proxy,
            connect_timeout=connect_timeout,
            receive_timeout=receive_timeout,
        )
        await communicate.save(out_path)
    except Exception as exc:  # noqa: BLE001 — class name only, see above
        failure = type(exc).__name__
    finally:
        if certifi_mod is not None:
            certifi_mod.where = original_where
    if failure is not None:
        raise RuntimeError(
            f"edge-tts synthesis failed ({failure}; "
            f"via {route}; connect_timeout={connect_timeout}s "
            f"receive_timeout={receive_timeout}s)"
        )
    size = os.path.getsize(out_path) if os.path.exists(out_path) else 0
    if size < 1000:
        raise RuntimeError(
            f"edge-tts produced an empty file ({size} bytes; via {route})"
        )
    return out_path
