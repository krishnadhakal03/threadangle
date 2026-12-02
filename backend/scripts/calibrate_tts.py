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
        text[: match.start("body")] + new_block + "\n" + text[match.start("end"):],
        encoding="utf-8",
    )


def run_calibration(
    *,
    voice: str | None = None,
    out_dir: str | Path | None = None,
    keep_audio: bool = False,
):
    """Synthesize the corpus, measure it, write the constants.

    Returns the :class:`CalibrationResult`. Raises on the first
    failure (synthesis, ffprobe, or the constants write) and writes
    nothing in that case — the constants file is only touched after
    all 10 measurements succeed.
    """
    voice = voice or os.getenv("EDGE_TTS_VOICE") or DEFAULT_VOICE
    edge_tts_version = importlib.metadata.version("edge-tts")
    tmp = Path(out_dir) if out_dir else Path(tempfile.mkdtemp(prefix="tts_calib_"))
    tmp.mkdir(parents=True, exist_ok=True)

    measurements = []
    for idx, sentence in enumerate(CORPUS, start=1):
        out_path = tmp / f"sentence_{idx:02d}.mp3"
        print(f"[{idx}/10] synthesizing ({voice}): {sentence[:60]}…")
        generate_edge_tts_sync(sentence, str(out_path), voice=voice)
        duration = measure_mp3_duration_seconds(str(out_path))
        print(f"[{idx}/10] {duration:.3f}s")
        measurements.append({"text": sentence, "duration_s": duration})

    result = compute_calibration(
        measurements,
        voice=voice,
        measured_at=date.today().isoformat(),
        edge_tts_version=edge_tts_version,
    )
    if not keep_audio and out_dir is None:
        for idx in range(1, 11):
            try:
                (tmp / f"sentence_{idx:02d}.mp3").unlink()
            except FileNotFoundError:
                pass
        try:
            tmp.rmdir()
        except OSError:
            pass
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Measure the Edge TTS voice and write the "
        "calibration constants (plan Appendix C)."
    )
    parser.add_argument(
        "--voice",
        default=None,
        help="Edge TTS voice (default: EDGE_TTS_VOICE or en-US-GuyNeural)",
    )
    parser.add_argument(
        "--out-dir",
        default=None,
        help="Keep the corpus MP3s in this directory (default: temp dir, deleted)",
    )
    parser.add_argument(
        "--keep-audio",
        action="store_true",
        help="Keep the corpus MP3s in the temp dir instead of deleting them",
    )
    args = parser.parse_args(argv)

    old = get_calibration()
    print("Old constants:")
    print(f"  measured={old['measured']} provenance={old['provenance']}")
    print(f"  WPM_MEDIAN={old['wpm_median']} CHARS_PER_SEC={old['chars_per_sec']}")
    print(f"  voice={old['voice']} measured_at={old['measured_at']}")
    try:
        result = run_calibration(
            voice=args.voice, out_dir=args.out_dir, keep_audio=args.keep_audio
        )
    except Exception as exc:  # noqa: BLE001 — fail visibly, write nothing
        print(f"CALIBRATION FAILED — constants unchanged: {exc}", file=sys.stderr)
        return 1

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
