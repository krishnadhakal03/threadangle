"""
Free high-quality TTS via Microsoft Edge's read-aloud service.

No API key, no credits, near-human neural voices. Used as the FIRST free
option in the voice fallback chain — ahead of gTTS (robotic) and pyttsx3
(requires espeak on the server).

Transport note (Dec 11, 2026): this does NOT use edge_tts.Communicate.
Its aiohttp transport rejects the websocket handshake when an egress
proxy returns ``Connection: upgrade, close`` (aiohttp demands the header
equal exactly "upgrade"), and edge-tts < 7.4 is rejected by Microsoft
outright (403, outdated Sec-MS-GEC version). Instead we reuse edge-tts'
protocol helpers (URL, DRM token, SSML, frame parsing) over the
``websockets`` library, which handles the proxy and the header list
correctly. One header must be dropped: WSS_HEADERS carries
Sec-WebSocket-Version, websockets adds its own, and Microsoft 400s on
the duplicate.
"""
from __future__ import annotations

import asyncio
import os
import ssl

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


def _ssl_context() -> ssl.SSLContext | None:
    """TLS context trusting the env CA bundle, or None for defaults.

    An egress proxy that re-signs TLS uses a CA outside the default
    bundle; verification stays ON either way.
    """
    bundle = _env_ca_bundle()
    if bundle:
        return ssl.create_default_context(cafile=bundle)
    return None


def _env_int(name: str, default: int) -> int:
    try:
        value = int(os.environ.get(name, "") or default)
    except ValueError:
        return default
    return value if value > 0 else default


def _build_headers() -> dict:
    """edge-tts websocket headers minus the one websockets adds itself.

    WSS_HEADERS includes Sec-WebSocket-Version; the websockets library
    sends its own, and Microsoft rejects the duplicated header (400).
    """
    from edge_tts.constants import WSS_HEADERS
    from edge_tts.drm import DRM

    return {
        name: value
        for name, value in DRM.headers_with_muid(WSS_HEADERS).items()
        if name.lower() != "sec-websocket-version"
    }


def _config_message() -> str:
    from edge_tts.protocol import date_to_string

    return (
        f"X-Timestamp:{date_to_string()}\r\n"
        "Content-Type:application/json; charset=utf-8\r\n"
        "Path:speech.config\r\n\r\n"
        '{"context":{"synthesis":{"audio":{"metadataoptions":{'
        '"sentenceBoundaryEnabled":"true","wordBoundaryEnabled":"false"'
        "},"
        '"outputFormat":"audio-24khz-48kbitrate-mono-mp3"'
        "}}}}\r\n"
    )


async def _synthesize_chunk(
    chunk: bytes,
    config,
    *,
    proxy: str | None,
    connect_timeout: int,
    receive_timeout: int,
) -> bytes:
    """One websocket turn: config + SSML in, MP3 bytes out."""
    import websockets
    from edge_tts.constants import SEC_MS_GEC_VERSION, WSS_URL
    from edge_tts.drm import DRM
    from edge_tts.protocol import (
        connect_id,
        date_to_string,
        get_headers_and_data,
        mkssml,
        ssml_headers_plus_data,
    )

    url = (
        f"{WSS_URL}&ConnectionId={connect_id()}"
        f"&Sec-MS-GEC={DRM.generate_sec_ms_gec()}"
        f"&Sec-MS-GEC-Version={SEC_MS_GEC_VERSION}"
    )
    audio = bytearray()
    async with websockets.connect(
        url,
        additional_headers=_build_headers(),
        proxy=proxy,
        ssl=_ssl_context(),
        open_timeout=connect_timeout,
    ) as websocket:
        await websocket.send(_config_message())
        await websocket.send(
            ssml_headers_plus_data(
                connect_id(), date_to_string(), mkssml(config, chunk)
            )
        )
        while True:
            message = await asyncio.wait_for(
                websocket.recv(), timeout=receive_timeout
            )
            if isinstance(message, str):
                data = message.encode("utf-8")
                parameters, _ = get_headers_and_data(
                    data, data.find(b"\r\n\r\n")
                )
                if parameters.get(b"Path") == b"turn.end":
                    break
            else:
                if len(message) < 2:
                    raise RuntimeError("binary frame missing header length")
                header_length = int.from_bytes(message[:2], "big")
                parameters, data = get_headers_and_data(message, header_length)
                if parameters.get(b"Path") == b"audio":
                    audio += data
    return bytes(audio)


async def _generate(
    text: str, out_path: str, voice: str, rate: str | None = None
) -> str:
    try:
        import websockets  # noqa: F401 — presence check, used per chunk
        from edge_tts.config import TTSConfig
        from edge_tts.text import (
            remove_incompatible_characters,
            split_text_by_byte_length,
        )
    except ImportError as exc:
        raise RuntimeError(
            "edge-tts/websockets is not installed "
            "(pip install 'edge-tts>=7.4.2' 'websockets>=17')"
        ) from exc
    from xml.sax.saxutils import escape

    # Validate voice/rate before the failure wrap so a bad preset fails
    # with its real message, not a generic synthesis error.
    config = TTSConfig(voice, rate or "+0%", "+0%", "+0Hz", "SentenceBoundary")
    chunks = list(
        split_text_by_byte_length(
            escape(remove_incompatible_characters(text)), 4096
        )
    )
    if not chunks:
        raise RuntimeError("edge-tts received no speakable text")

    proxy = _resolve_proxy()
    # 60s default: behind an approval-gated egress proxy the connect
    # can legitimately wait on a human tap; 10s timed out twice in
    # live renders (Dec 11, 2026) and silently degraded the voice.
    connect_timeout = _env_int("EDGE_TTS_CONNECT_TIMEOUT_S", 60)
    receive_timeout = _env_int("EDGE_TTS_RECEIVE_TIMEOUT_S", 30)
    route = _safe_proxy_label(proxy)

    # Capture only the exception CLASS name, then raise AFTER the
    # except block: transport errors can embed the proxy URL (with
    # credentials) in their message, and `raise ... from None` still
    # leaves the original on __context__. Raising outside the handler
    # means no chain anywhere carries the secret.
    failure: str | None = None
    audio = b""
    # One retry on TimeoutError: a timed-out first connect (approval
    # gate, cold proxy) usually succeeds immediately after, and the
    # fallback chain's next voice is audibly worse.
    for attempt in range(2):
        try:
            parts = []
            for chunk in chunks:
                parts.append(
                    await _synthesize_chunk(
                        chunk,
                        config,
                        proxy=proxy,
                        connect_timeout=connect_timeout,
                        receive_timeout=receive_timeout,
                    )
                )
            audio = b"".join(parts)
            failure = None
            break
        except Exception as exc:  # noqa: BLE001 — class name only, see above
            failure = type(exc).__name__
            if failure != "TimeoutError" or attempt == 1:
                break
    if failure is not None:
        raise RuntimeError(
            f"edge-tts synthesis failed ({failure}; "
            f"via {route}; connect_timeout={connect_timeout}s "
            f"receive_timeout={receive_timeout}s)"
        )
    if len(audio) < 1000:
        raise RuntimeError(
            f"edge-tts produced an empty file ({len(audio)} bytes; via {route})"
        )
    with open(out_path, "wb") as handle:
        handle.write(audio)
    return out_path
