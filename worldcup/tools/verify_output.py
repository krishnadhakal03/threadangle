"""
worldcup/tools/verify_output.py — check a rendered MP4 really has picture + sound.

    python -m worldcup.tools.verify_output worldcup/output/final/<file>.mp4

Prints ffprobe stream info, extracts 4 frames (+ a side-by-side strip) next to
the video, and fails if any sampled frame is (near) black. Audio in ffprobe alone
is NOT proof of a working video — always look at frames/strip.png.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
FFPROBE = shutil.which("ffprobe") or "ffprobe"


def main(path: str) -> int:
    mp4 = Path(path)
    info = json.loads(subprocess.run(
        [FFPROBE, "-v", "error", "-show_entries",
         "stream=codec_type,codec_name,width,height,r_frame_rate:format=duration",
         "-of", "json", str(mp4)], capture_output=True, text=True, check=True).stdout)
    dur = float(info["format"]["duration"])
    streams = {s["codec_type"]: s for s in info["streams"]}
    v, a = streams.get("video"), streams.get("audio")
    ok = bool(v and a)
    print(f"file      : {mp4}")
    print(f"duration  : {dur:.2f}s")
    print(f"video     : {v and (v['codec_name'], v['width'], v['height'], v['r_frame_rate'])}")
    print(f"audio     : {a and a['codec_name']}")

    # Audio stream can exist but be pure silence — measure it.
    if a:
        vd = subprocess.run([FFMPEG, "-v", "info", "-i", str(mp4), "-vn", "-af", "volumedetect",
                             "-f", "null", "-"], capture_output=True, text=True).stderr
        mv = [l for l in vd.splitlines() if "max_volume" in l]
        peak = float(mv[-1].split("max_volume:")[1].split("dB")[0]) if mv else -91.0
        silent = peak < -50
        ok &= not silent
        print(f"audio peak: {peak:.1f} dB{'  <-- SILENT' if silent else ''}")

    out = mp4.with_suffix("").parent / f"{mp4.stem}_frames"
    out.mkdir(exist_ok=True)
    frames = []
    for frac in (0.05, 0.3, 0.6, 0.9):
        t = dur * frac
        png = out / f"t{t:05.1f}s.png"
        subprocess.run([FFMPEG, "-v", "error", "-y", "-ss", f"{t:.2f}", "-i", str(mp4),
                        "-frames:v", "1", str(png)], check=True)
        # share of pixels brighter than near-black (dark themes are fine,
        # an empty frame is not)
        px = subprocess.run(
            [FFMPEG, "-v", "error", "-i", str(png), "-vf", "format=gray,scale=108:192",
             "-f", "rawvideo", "-"], capture_output=True, check=True).stdout
        lit = sum(b > 40 for b in px) / len(px)
        black = lit < 0.01
        ok &= not black
        frames.append(png)
        print(f"frame {t:5.1f}s: {lit*100:5.1f}% lit pixels{'  <-- BLANK' if black else ''}")
    strip = out / "strip.png"
    subprocess.run([FFMPEG, "-v", "error", "-y", *sum([["-i", str(f)] for f in frames], []),
                    "-filter_complex",
                    "".join(f"[{i}:v]scale=270:-1[s{i}];" for i in range(4))
                    + "".join(f"[s{i}]" for i in range(4)) + "hstack=4",
                    str(strip)], check=True)
    print(f"strip     : {strip}")
    print("RESULT    :", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    sys.exit(main(sys.argv[1]))
