"""Calibrate the Edge TTS voice (Gate 2, plan Appendix C).

Synthesizes the 10 fixed corpus sentences with the default Edge TTS
voice via the PRODUCTION ``generate_edge_tts_sync()`` (not a copy),
times each MP3 with ffprobe, computes the median rates + worst
residual, and rewrites ONLY the generated constants block in
``backend/utils/tts_calibration.py`` (between the BEGIN/END GENERATED
CONSTANTS markers). Prints old vs new constants. Exits non-zero and
writes NOTHING if any sentence fails to synthesize or measure — a
partial calibration is worse than none.

Usage (from ``backend/``):
    venv/bin/python scripts/calibrate_tts.py [--voice VOICE]
        [--out-dir DIR] [--keep-audio]
    venv-gpu\\Scripts\\python.exe scripts/calibrate_tts.py
        --provider kokoro [--kokoro-voice af_heart]

The ``--provider kokoro`` run (Gate 7) measures the SAME corpus
against Kokoro audio instead of Edge audio and rewrites ONLY the
``BEGIN/END KOKORO GENERATED CONSTANTS`` block in
``backend/utils/tts_calibration.py`` — the Edge constants are never
touched by a Kokoro run, and vice versa. Kokoro audio is timed
from the WAV header (``local_tts.measure_wav_duration_seconds``),
not ffprobe; the Edge run still uses ffprobe on MP3s. Run it on
the laptop, after the blind comparison's model is installed.

``--provider pyttsx3`` (#148) synthesizes through the production
pyttsx3 fallback path (rate 180, default voice, ``_post_process_voice``)
and times the post-processed WAV header; rewrites only the PYTTSX3
block. Edge/Kokoro stay UNMEASURED: Edge is gated on the user's network
approval for speech.platform.bing.com, Kokoro on installing
kokoro+torch and the ~327MB model.

VM result, 2026-12-02 — edge-tts UNREACHABLE from this VM (three
attempts, all against speech.platform.bing.com:443):
  1. proxy env vars UNSET: aiohttp ``ClientConnectorSSLError``
     ``[SSL: WRONG_VERSION_NUMBER]`` — direct TLS is intercepted.
  2. proxy env vars SET: same error — aiohttp ignores env proxies,
     so the request still went direct.
  3. explicit ``proxy=`` argument to ``edge_tts.Communicate``:
     the request reached the egress proxy, which MITMs TLS with a
     self-signed certificate —
     ``ClientConnectorCertificateError ... self-signed certificate in
     certificate chain``. Disabling certificate verification to get
     past this was NOT done (a TLS-verification bypass is not a
     calibration step). The constants therefore stay UNMEASURED on
     this VM; run this script on the laptop, where the voice is
     reachable, and commit the measured numbers as data.
"""
from __future__ import annotations

import argparse
import importlib.metadata
import os
import re
import sys
import tempfile
from datetime import date
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from utils.edge_tts import DEFAULT_VOICE, generate_edge_tts_sync  # noqa: E402
from utils.tts_calibration import (  # noqa: E402
    CORPUS,
    CORPUS_SHA,
    compute_calibration,
    get_calibration,
    get_gtts_calibration,
    get_kokoro_calibration,
    get_pyttsx3_calibration,
    measure_mp3_duration_seconds,
)

CONSTANTS_PATH = BACKEND_DIR / "utils" / "tts_calibration.py"

_GENERATED_BLOCK_RE = re.compile(
    r"(?P<start># BEGIN GENERATED CONSTANTS.*?)\n"
    r"(?P<body>.*?)"
    r"(?P<end># END GENERATED CONSTANTS)",
    re.DOTALL,
)


def _render_constants_block(result) -> str:
    """The generated block text for a measured calibration result."""
    lines = [
        "# BEGIN GENERATED CONSTANTS — rewritten by scripts/calibrate_tts.py",
        "# (and POST /api/creative/tts-calibration). Never edit by hand.",
        f"WPM_MEDIAN: float = {result.wpm_median:.2f}",
        f"CHARS_PER_SEC: float = {result.chars_per_sec:.2f}",
        f'VOICE: str = "{result.voice}"',
        f'MEASURED_AT: str | None = "{result.measured_at}"',
        f'EDGE_TTS_VERSION: str | None = "{result.edge_tts_version}"',
        f"WORST_RESIDUAL_PCT: float | None = {result.worst_residual_pct:.2f}",
        "MEASURED: bool = True",
        f'PROVENANCE: str = "MEASURED {result.measured_at} voice '
        f'{result.voice} edge-tts {result.edge_tts_version} corpus '
        f'{CORPUS_SHA[:12]}"',
    ]
    return "\n".join(lines)


def write_constants(result) -> None:
    """Rewrite ONLY the generated constants block in
    ``tts_calibration.py``; everything else in the file is untouched."""
    text = CONSTANTS_PATH.read_text(encoding="utf-8")
    match = _GENERATED_BLOCK_RE.search(text)
    if not match:
        raise RuntimeError(
            f"Generated-constants markers not found in {CONSTANTS_PATH} "
            "— refusing to rewrite the file."
        )
    new_block = _render_constants_block(result)
    CONSTANTS_PATH.write_text(
        text[: match.start()] + new_block + "\n" + text[match.start("end"):],
        encoding="utf-8",
    )


_KOKORO_BLOCK_RE = re.compile(
    r"(?P<start># BEGIN KOKORO GENERATED CONSTANTS.*?)\n"
    r"(?P<body>.*?)"
    r"(?P<end># END KOKORO GENERATED CONSTANTS)",
    re.DOTALL,
)


def _render_kokoro_constants_block(result) -> str:
    """The generated Kokoro block text for a measured result.

    ``result.edge_tts_version`` carries the kokoro package version
    here (``compute_calibration`` is provider-agnostic and its
    version field is named for Edge) — it is rendered as
    ``KOKORO_VERSION``, never as an Edge version.
    """
    lines = [
        "# BEGIN KOKORO GENERATED CONSTANTS — rewritten by scripts/calibrate_tts.py --provider kokoro",
        "# (and never by the Edge run). Never edit by hand.",
        f"KOKORO_WPM_MEDIAN: float = {result.wpm_median:.2f}",
        f"KOKORO_CHARS_PER_SEC: float = {result.chars_per_sec:.2f}",
        f'KOKORO_VOICE: str = "{result.voice}"',
        f'KOKORO_MEASURED_AT: str | None = "{result.measured_at}"',
        f'KOKORO_VERSION: str | None = "{result.edge_tts_version}"',
        f"KOKORO_WORST_RESIDUAL_PCT: float | None = {result.worst_residual_pct:.2f}",
        "KOKORO_MEASURED: bool = True",
        f'KOKORO_PROVENANCE: str = "MEASURED {result.measured_at} voice '
        f'{result.voice} kokoro {result.edge_tts_version} corpus '
        f'{CORPUS_SHA[:12]}"',
    ]
    return "\n".join(lines)


def write_kokoro_constants(result) -> None:
    """Rewrite ONLY the Kokoro generated constants block in
    ``tts_calibration.py``; the Edge block and everything else in
    the file are untouched."""
    text = CONSTANTS_PATH.read_text(encoding="utf-8")
    match = _KOKORO_BLOCK_RE.search(text)
    if not match:
        raise RuntimeError(
            f"Kokoro generated-constants markers not found in {CONSTANTS_PATH} "
            "— refusing to rewrite the file."
        )
    new_block = _render_kokoro_constants_block(result)
    CONSTANTS_PATH.write_text(
        text[: match.start()] + new_block + "\n" + text[match.start("end"):],
        encoding="utf-8",
    )


_GTTS_BLOCK_RE = re.compile(
    r"(?P<start># BEGIN GTTS GENERATED CONSTANTS.*?)\n"
    r"(?P<body>.*?)"
    r"(?P<end># END GTTS GENERATED CONSTANTS)",
    re.DOTALL,
)


def _render_gtts_constants_block(result) -> str:
    """Generated gTTS block; ``result.edge_tts_version`` carries the
    gtts package version here (rendered as ``GTTS_VERSION``)."""
    lines = [
        "# BEGIN GTTS GENERATED CONSTANTS — rewritten by scripts/calibrate_tts.py --provider gtts",
        "# (never by the Edge or Kokoro runs). Never edit by hand.",
        f"GTTS_WPM_MEDIAN: float = {result.wpm_median:.2f}",
        f"GTTS_CHARS_PER_SEC: float = {result.chars_per_sec:.2f}",
        f'GTTS_VOICE: str = "{result.voice}"',
        f'GTTS_MEASURED_AT: str | None = "{result.measured_at}"',
        f'GTTS_VERSION: str | None = "{result.edge_tts_version}"',
        f"GTTS_WORST_RESIDUAL_PCT: float | None = {result.worst_residual_pct:.2f}",
        "GTTS_MEASURED: bool = True",
        f'GTTS_PROVENANCE: str = "MEASURED {result.measured_at} voice '
        f'{result.voice} gtts {result.edge_tts_version} corpus '
        f'{CORPUS_SHA[:12]}"',
    ]
    return "\n".join(lines)


def write_gtts_constants(result) -> None:
    """Rewrite ONLY the gTTS generated constants block."""
    text = CONSTANTS_PATH.read_text(encoding="utf-8")
    match = _GTTS_BLOCK_RE.search(text)
    if not match:
        raise RuntimeError(
            f"gTTS generated-constants markers not found in {CONSTANTS_PATH} "
            "— refusing to rewrite the file."
        )
    new_block = _render_gtts_constants_block(result)
    CONSTANTS_PATH.write_text(
        text[: match.start()] + new_block + "\n" + text[match.start("end"):],
        encoding="utf-8",
    )


_PYTTSX3_BLOCK_RE = re.compile(
    r"(?P<start># BEGIN PYTTSX3 GENERATED CONSTANTS.*?)\n"
    r"(?P<body>.*?)"
    r"(?P<end># END PYTTSX3 GENERATED CONSTANTS)",
    re.DOTALL,
)

#: Production pyttsx3 rate (routes/voice_gen.py: setProperty('rate', 180)).
PYTTSX3_RATE = 180


def _render_pyttsx3_constants_block(result) -> str:
    """Generated pyttsx3 block; ``result.edge_tts_version`` carries the
    pyttsx3 package version (rendered as ``PYTTSX3_VERSION``)."""
    lines = [
        "# BEGIN PYTTSX3 GENERATED CONSTANTS — rewritten by scripts/calibrate_tts.py --provider pyttsx3",
        "# (never by the other provider runs). Never edit by hand.",
        f"PYTTSX3_WPM_MEDIAN: float = {result.wpm_median:.2f}",
        f"PYTTSX3_CHARS_PER_SEC: float = {result.chars_per_sec:.2f}",
        f'PYTTSX3_VOICE: str = "{result.voice}"',
        f'PYTTSX3_MEASURED_AT: str | None = "{result.measured_at}"',
        f'PYTTSX3_VERSION: str | None = "{result.edge_tts_version}"',
        f"PYTTSX3_WORST_RESIDUAL_PCT: float | None = {result.worst_residual_pct:.2f}",
        "PYTTSX3_MEASURED: bool = True",
        f'PYTTSX3_PROVENANCE: str = "MEASURED {result.measured_at} voice '
        f'{result.voice} pyttsx3 {result.edge_tts_version} corpus '
        f'{CORPUS_SHA[:12]}"',
    ]
    return "\n".join(lines)


def write_pyttsx3_constants(result) -> None:
    """Rewrite ONLY the pyttsx3 generated constants block."""
    text = CONSTANTS_PATH.read_text(encoding="utf-8")
    match = _PYTTSX3_BLOCK_RE.search(text)
    if not match:
        raise RuntimeError(
            f"pyttsx3 generated-constants markers not found in {CONSTANTS_PATH} "
            "— refusing to rewrite the file."
        )
    new_block = _render_pyttsx3_constants_block(result)
    CONSTANTS_PATH.write_text(
        text[: match.start()] + new_block + "\n" + text[match.start("end"):],
        encoding="utf-8",
    )


def _synthesize_pyttsx3_production(sentence: str, out_path: Path) -> None:
    """Same path as routes/voice_gen.py's pyttsx3 fallback: default
    voice, rate 180, save_to_file → size check → _post_process_voice."""
    import pyttsx3

    from routes.voice_gen import (
        _post_process_voice,
        _require_audio,
        _wait_for_audio_file,
    )

    engine = pyttsx3.init()
    engine.setProperty("rate", PYTTSX3_RATE)
    engine.save_to_file(sentence, str(out_path))
    engine.runAndWait()
    _wait_for_audio_file(str(out_path))
    _require_audio(str(out_path), "pyttsx3")
    _post_process_voice(str(out_path))


def measure_wav_duration_seconds_local(path: str) -> float:
    """WAV-header duration (stdlib ``wave``; no local_tts import so the
    pyttsx3 run needs no kokoro/torch)."""
    import wave

    with wave.open(path, "rb") as wav:
        frames, rate = wav.getnframes(), wav.getframerate()
    if rate <= 0 or frames <= 0:
        raise RuntimeError(f"no audio frames in {path}")
    return frames / rate


def run_calibration(
    *,
    voice: str | None = None,
    out_dir: str | Path | None = None,
    keep_audio: bool = False,
    provider: str = "edge",
):
    """Synthesize the corpus, measure it, write the constants.

    Returns the :class:`CalibrationResult`. Raises on the first
    failure (synthesis, ffprobe, or the constants write) and writes
    nothing in that case — the constants file is only touched after
    all 10 measurements succeed. ``provider="kokoro"`` synthesizes
    with Kokoro (``utils.local_tts``) to WAV and times from the WAV
    header; the Edge path is unchanged. The caller writes the
    matching block (``write_constants`` for Edge,
    ``write_kokoro_constants`` for Kokoro) — this function never
    writes the file itself.
    """
    is_kokoro = provider == "kokoro"
    is_gtts = provider == "gtts"
    is_pyttsx3 = provider == "pyttsx3"
    if is_pyttsx3:
        voice = voice or "default"
        provider_version = importlib.metadata.version("pyttsx3")
    elif is_gtts:
        voice = voice or "gtts-en"
        provider_version = importlib.metadata.version("gtts")
    elif is_kokoro:
        from utils.local_tts import (
            DEFAULT_VOICE as KOKORO_DEFAULT_VOICE,
        )
        from utils.local_tts import (
            measure_wav_duration_seconds,
            synthesize_kokoro,
        )

        voice = voice or os.getenv("KOKORO_VOICE") or KOKORO_DEFAULT_VOICE
        provider_version = importlib.metadata.version("kokoro")
    else:
        voice = voice or os.getenv("EDGE_TTS_VOICE") or DEFAULT_VOICE
        provider_version = importlib.metadata.version("edge-tts")
    suffix = ".wav" if (is_kokoro or is_pyttsx3) else ".mp3"
    tmp = Path(out_dir) if out_dir else Path(tempfile.mkdtemp(prefix="tts_calib_"))
    tmp.mkdir(parents=True, exist_ok=True)

    measurements = []
    for idx, sentence in enumerate(CORPUS, start=1):
        out_path = tmp / f"sentence_{idx:02d}{suffix}"
        print(f"[{idx}/10] synthesizing ({provider} {voice}): {sentence[:60]}…")
        if is_kokoro:
            synthesize_kokoro(sentence, str(out_path), voice=voice)
            duration = measure_wav_duration_seconds(str(out_path))
        elif is_pyttsx3:
            _synthesize_pyttsx3_production(sentence, out_path)
            duration = measure_wav_duration_seconds_local(str(out_path))
        elif is_gtts:
            from gtts import gTTS

            gTTS(text=sentence, lang="en").save(str(out_path))
            duration = measure_mp3_duration_seconds(str(out_path))
        else:
            generate_edge_tts_sync(sentence, str(out_path), voice=voice)
            duration = measure_mp3_duration_seconds(str(out_path))
        print(f"[{idx}/10] {duration:.3f}s")
        measurements.append({"text": sentence, "duration_s": duration})

    result = compute_calibration(
        measurements,
        voice=voice,
        measured_at=date.today().isoformat(),
        # Field is named for Edge; for Kokoro it carries the kokoro
        # package version (rendered as KOKORO_VERSION).
        edge_tts_version=provider_version,
    )
    if not keep_audio and out_dir is None:
        for idx in range(1, 11):
            try:
                (tmp / f"sentence_{idx:02d}{suffix}").unlink()
            except FileNotFoundError:
                pass
        try:
            tmp.rmdir()
        except OSError:
            pass
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Measure the Edge TTS voice (or Kokoro with "
        "--provider kokoro) and write the calibration constants "
        "(plan Appendix C)."
    )
    parser.add_argument(
        "--provider",
        default="edge",
        choices=["edge", "kokoro", "gtts", "pyttsx3"],
        help="Voice to measure: edge (default) or kokoro (Gate 7; "
        "rewrites only the Kokoro constants block) or gtts (#163; "
        "rewrites only the gTTS constants block)",
    )
    parser.add_argument(
        "--voice",
        default=None,
        help="Edge TTS voice (default: EDGE_TTS_VOICE or en-US-GuyNeural); "
        "with --provider kokoro, the Kokoro voice (default: KOKORO_VOICE or af_heart)",
    )
    parser.add_argument(
        "--out-dir",
        default=None,
        help="Keep the corpus audio in this directory (default: temp dir, deleted)",
    )
    parser.add_argument(
        "--keep-audio",
        action="store_true",
        help="Keep the corpus audio in the temp dir instead of deleting them",
    )
    args = parser.parse_args(argv)

    is_kokoro = args.provider == "kokoro"
    is_gtts = args.provider == "gtts"
    is_pyttsx3 = args.provider == "pyttsx3"
    old = (
        get_pyttsx3_calibration()
        if is_pyttsx3
        else get_gtts_calibration()
        if is_gtts
        else get_kokoro_calibration() if is_kokoro else get_calibration()
    )
    print("Old constants:")
    print(f"  measured={old['measured']} provenance={old['provenance']}")
    print(f"  WPM_MEDIAN={old['wpm_median']} CHARS_PER_SEC={old['chars_per_sec']}")
    print(f"  voice={old['voice']} measured_at={old['measured_at']}")
    try:
        result = run_calibration(
            voice=args.voice,
            out_dir=args.out_dir,
            keep_audio=args.keep_audio,
            provider=args.provider,
        )
    except Exception as exc:  # noqa: BLE001 — fail visibly, write nothing
        print(f"CALIBRATION FAILED — constants unchanged: {exc}", file=sys.stderr)
        return 1

    if is_pyttsx3:
        write_pyttsx3_constants(result)
    elif is_gtts:
        write_gtts_constants(result)
    elif is_kokoro:
        write_kokoro_constants(result)
    else:
        write_constants(result)
    print("New constants (written to utils/tts_calibration.py):")
    for key, value in result.as_dict().items():
        if key != "per_sentence":
            print(f"  {key}={value}")
    print("Re-measurement complete. Restart the backend so the new "
          "constants take effect.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
