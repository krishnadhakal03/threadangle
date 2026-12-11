"""Remotion motion-plate segments (task #140, Gate 1 ADOPT-PARTIAL).

Remotion replaces ONLY motion-plate scenes and ONLY when the user opts
in per video (``motion_engine=remotion``) AND the server flag
``REMOTION_ENABLED`` is on. This module never runs at import time and
needs no network; the render worker calls it from the motion-plate
branch only.

* ``build_scene_props`` — pure: scene + word timings -> composition
  props + reveal records (reveal-sync rule, #141).
* ``render_remotion_segment`` — chunked, locked, bounded render of one
  muted 1080x1920 MP4 of exactly the scene duration.
"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from utils.caption_generator import _normalize_word_token
from utils.reveal_sync import reveal_time_for_phrase

FPS = 30
CHUNK_FRAMES = 90
BLACK_LUMA_THRESHOLD = 4.0  # of 255
LOCK_FRESH_S = 30 * 60
DEFAULT_CHUNK_TIMEOUT_S = 600
DEFAULT_LOCK_WAIT_S = 900
LOCK_POLL_S = 5.0
# Words before the scene start that still count as "in" the scene
# (whisper boundary jitter) — also the ``after_s`` stored on reveals so
# check_reveals searches the same window.
WINDOW_SLACK_S = 0.1

TEMPLATES = ("DataPage", "HookFirst", "EndCard")

REPO_ROOT = Path(__file__).resolve().parents[2]
REMOTION_DIR = REPO_ROOT / "remotion"


class RemotionUnavailable(RuntimeError):
    """The Remotion toolchain is not installed on this machine."""


class RemotionRenderError(RuntimeError):
    """A render, assertion, or lock wait failed (message carries why)."""


# ── flag / toolchain ────────────────────────────────────────────────
def remotion_enabled() -> bool:
    return os.getenv("REMOTION_ENABLED", "").strip().lower() in ("1", "true", "yes")


def _remotion_bin() -> Path:
    return REMOTION_DIR / "node_modules" / ".bin" / "remotion"


def check_toolchain() -> Path:
    """Return the remotion CLI path or raise RemotionUnavailable."""
    binary = _remotion_bin()
    if not binary.exists():
        raise RemotionUnavailable(
            f"Remotion toolchain missing ({binary}). Fix: "
            f"`cd {REMOTION_DIR} && npm install && npx remotion browser ensure`."
        )
    return binary


def template_for_part(part: str | None) -> str:
    p = (part or "").strip().lower()
    if p == "cta":
        return "EndCard"
    if p == "hook":
        return "HookFirst"
    return "DataPage"


# ── props ───────────────────────────────────────────────────────────
def _get(scene, key, default=None):
    if isinstance(scene, dict):
        return scene.get(key, default)
    return getattr(scene, key, default)


_NUM_RE = re.compile(
    r"[$£€]?\d[\d,]*(?:\.\d+)?(?:\s?[-–—]\s?\d[\d,]*(?:\.\d+)?)?\s?%?"
)
_STOP = {
    "the", "and", "for", "with", "that", "this", "your", "you", "are",
    "was", "from", "have", "has", "into", "out", "get", "its", "not",
}


def _clip(text: str, n: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


_ONES = [
    "zero", "one", "two", "three", "four", "five", "six", "seven",
    "eight", "nine", "ten", "eleven", "twelve", "thirteen", "fourteen",
    "fifteen", "sixteen", "seventeen", "eighteen", "nineteen",
]
_TENS = ["", "", "twenty", "thirty", "forty", "fifty", "sixty",
         "seventy", "eighty", "ninety"]


def _number_words(n: int) -> list[str]:
    """Spoken forms of an integer as whisper may transcribe them:
    159 -> "one hundred fifty nine" and "one fifty nine"."""
    if n < 0 or n > 9999:
        return []
    if n < 20:
        return [_ONES[n]]
    if n < 100:
        tens, ones = divmod(n, 10)
        return [_TENS[tens] + (f" {_ONES[ones]}" if ones else "")]
    if n < 1000:
        hundreds, rest = divmod(n, 100)
        forms = [f"{_ONES[hundreds]} hundred"]
        if rest:
            forms = [
                f"{_ONES[hundreds]} hundred {_number_words(rest)[0]}",
                f"{_ONES[hundreds]} {_number_words(rest)[0]}",
            ]
        return forms
    thousands, rest = divmod(n, 1000)
    forms = [f"{_number_words(thousands)[0]} thousand"]
    if rest:
        forms = [f"{forms[0]} {_number_words(rest)[0]}"]
    return forms


def _stat_variants(token: str) -> list[str]:
    """Spoken forms to look for. Whisper may emit ``60%``, ``60``,
    ``60 percent`` or number words (``one hundred fifty nine`` for
    159 — e2e Dec 11: digit-only variants never anchored, so the stat
    reveal fell to the scene's last word and the number never showed
    mid-scene). The caption normaliser already maps one..ten to
    digits. A range (``1-2``) anchors on its first number."""
    t = token.strip()
    first = re.split(r"\s?[-–—]\s?", t)[0]
    digits = re.sub(r"[^\d.]", "", first.replace(",", ""))
    out = [t]
    if digits:
        pct = "%" in t and not re.search(r"[-–—]", t)
        out += [f"{digits} percent"] if pct else []
        out += [digits, first.strip()]
        if re.fullmatch(r"\d+", digits):
            for words in _number_words(int(digits)):
                out.append(words + (" percent" if pct else ""))
                if pct:
                    out.append(words)
    seen, uniq = set(), []
    for v in out:
        if v and v not in seen:
            seen.add(v)
            uniq.append(v)
    return uniq


def _frame(t: float, start_s: float, duration_frames: int) -> int:
    """Scene-relative frame for absolute time ``t``. ceil, so rounding
    can only make a reveal later than the word, never earlier."""
    f = math.ceil(round((t - start_s) * FPS, 6))
    return max(0, min(duration_frames - 1, f))


def build_scene_props(scene, words: list[dict], template: str) -> tuple[dict, list[dict]]:
    """Composition props + reveal records for one scene. Pure.

    Reveal frames come only from real word timings. When a phrase cannot
    be anchored the reveal falls to the LAST narration word of the scene
    (late is safe, early breaks the rule) and that word is the recorded
    phrase so QA C4 can check it.
    """
    if template not in TEMPLATES:
        raise ValueError(f"unknown Remotion template {template!r}")
    start_s = float(_get(scene, "start_s", 0.0) or 0.0)
    end_s = float(_get(scene, "end_s", start_s) or start_s)
    idx = _get(scene, "idx", None)
    sid = f"scene{idx}" if idx is not None else "scene"
    duration_frames = max(1, round((end_s - start_s) * FPS))
    after_s = max(0.0, start_s - WINDOW_SLACK_S)
    win = [
        w for w in (words or [])
        if after_s <= float(w.get("start", 0.0)) < end_s
        and _normalize_word_token(w.get("word", ""))
    ]
    reveals: list[dict] = []
    all_words = [
        w for w in (words or []) if _normalize_word_token(w.get("word", ""))
    ]

    def record(rid: str, t: float | None, phrase: str | None,
               occurrence: int = 0) -> int:
        """Frame for time ``t`` (or the last-word fallback); records the
        reveal. No timed words at all -> last frame, nothing to check.
        ``t`` outside the scene clamps into it: spoken before the scene
        -> frame 0 (never early); spoken after -> last frame, which
        C4 will flag as ahead of the voice (honest, not hidden)."""
        if t is None:
            if not win:
                return duration_frames - 1
            last = win[-1]
            t, phrase, occurrence = float(last["start"]), str(last["word"]), 0
            # Occurrence of that exact word up to the fallback point,
            # so check_reveals re-finds the same instance.
            toks = [_normalize_word_token(w.get("word", "")) for w in all_words]
            target = _normalize_word_token(phrase)
            occurrence = sum(
                1 for w, tok in zip(all_words, toks)
                if tok == target and float(w["start"]) < t
            )
        frame = _frame(t, start_s, duration_frames)
        if phrase:
            reveals.append({
                "id": f"{sid}:{rid}",
                "at_s": round(start_s + frame / FPS, 3),
                "phrase": phrase,
                "occurrence": occurrence,
                "after_s": 0.0,
            })
        return frame

    def anchor(candidates: list[str]) -> tuple[float | None, str | None, int]:
        """Nearest spoken occurrence to the scene window, searching the
        WHOLE narration: per-scene drift means the stat word is often
        spoken seconds before its planned scene starts (e2e Dec 11:
        "159" spoken ~3s early, window-only search never anchored and
        the stat never showed). In-window matches win; otherwise the
        closest occurrence, clamped into the scene by ``record``."""
        best: tuple[float, float, str, int] | None = None
        for c in candidates:
            occurrence = 0
            while True:
                t = reveal_time_for_phrase(all_words, c, occurrence, 0.0)
                if t is None:
                    break
                dist = 0.0 if start_s <= t < end_s else min(
                    abs(t - start_s), abs(t - end_s)
                )
                if best is None or dist < best[0]:
                    best = (dist, t, c, occurrence)
                if dist == 0.0:
                    return t, c, occurrence
                occurrence += 1
        if best is None:
            return None, None, 0
        return best[1], best[2], best[3]

    def first_word() -> tuple[float | None, str | None, int]:
        if not win:
            return None, None, 0
        t, phrase = float(win[0]["start"]), str(win[0]["word"])
        target = _normalize_word_token(phrase)
        occurrence = sum(
            1 for w in all_words
            if _normalize_word_token(w.get("word", "")) == target
            and float(w["start"]) < t
        )
        return t, phrase, occurrence

    raw_text = str(_get(scene, "on_screen_text", "") or "").strip()
    narration = str(_get(scene, "narration_text", "") or "").strip()
    lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
    if not lines and narration:
        lines = [narration]

    # Headline reveal = first narration word of the scene.
    ht, hp, ho = first_word()

    if template in ("HookFirst", "EndCard"):
        headline = _clip(lines[0], 80) if lines else ""
        subline = _clip(" ".join(lines[1:]), 90) if len(lines) > 1 else ""
        props = {
            "headline": headline,
            "subline": subline,
            "revealFrame": record("headline", ht, hp, ho),
            "durationInFrames": duration_frames,
        }
        return props, reveals

    # DataPage: first number-like token becomes the stat.
    stat, stat_line = "", -1
    for i, ln in enumerate(lines):
        m = _NUM_RE.search(ln)
        if m:
            stat, stat_line = m.group(0).strip(), i
            break
    headline, rest = "", list(lines)
    if stat:
        remainder = _NUM_RE.sub("", lines[stat_line], count=1).strip(" -–—:,.")
        rest = lines[:stat_line] + lines[stat_line + 1:]
        if remainder:
            headline = remainder
        elif rest:
            headline, rest = rest[0], rest[1:]
    elif rest:
        headline, rest = rest[0], rest[1:]
    kicker_part = str(_get(scene, "part", "") or "").strip().lower()
    kicker = "" if kicker_part in ("", "body") else kicker_part.replace("_", " ").upper()

    props: dict = {
        "kicker": kicker,
        "stat": stat,
        "headline": _clip(headline, 70),
        "rows": [],
        "source": "",
        "durationInFrames": duration_frames,
    }
    props["headlineRevealFrame"] = record("headline", ht, hp, ho) if headline else 0
    if stat:
        st, sp, so = anchor(_stat_variants(stat))
        props["statRevealFrame"] = record("stat", st, sp, so)
    else:
        props["statRevealFrame"] = 0
    for n, label in enumerate(rest[:3]):
        cands = [
            w for w in re.split(r"\s+", label)
            if len(_normalize_word_token(w)) > 2
            and _normalize_word_token(w) not in _STOP
        ]
        rt, rp, ro = anchor(cands[:1] + cands[1:4])
        props["rows"].append({
            "label": _clip(label, 48),
            "revealFrame": record(f"row{n}", rt, rp, ro),
        })
    return props, reveals


# ── render lock ─────────────────────────────────────────────────────
def _lock_path() -> Path:
    return Path(os.getenv("REMOTION_RENDER_LOCK") or Path.home() / "workspace" / ".render_lock")


def _acquire_lock(composition: str, wait_s: float, poll_s: float) -> Path:
    """Take ``~/workspace/.render_lock``. A fresh (<30 min) foreign lock
    is waited on (bounded) then fails loudly — never stomped. A stale
    lock is replaced."""
    path = _lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + wait_s
    while True:
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                age = time.time() - path.stat().st_mtime
            except FileNotFoundError:
                continue  # released between our attempts
            if age >= LOCK_FRESH_S:
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
                continue
            if time.monotonic() >= deadline:
                try:
                    holder = path.read_text(encoding="utf-8")[:200]
                except OSError:
                    holder = "?"
                raise RemotionRenderError(
                    f"Render lock {path} is held by another render ({holder!r}, "
                    f"{int(age)}s old); waited {wait_s:.0f}s — not stomping it."
                )
            time.sleep(poll_s)
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"pid": os.getpid(), "composition": composition}))
        return path


# ── render ──────────────────────────────────────────────────────────
def _tail(text: str | bytes | None, n: int = 1500) -> str:
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    return (text or "")[-n:]


def _mean_luma(video: Path, t: float) -> float:
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-ss", f"{t:.3f}", "-i", str(video), "-frames:v", "1",
         "-vf", "signalstats,metadata=print:key=lavfi.signalstats.YAVG:file=-",
         "-f", "null", "-"],
        capture_output=True, text=True, timeout=120,
    )
    m = re.search(r"YAVG=([\d.]+)", proc.stdout or "")
    if not m:
        raise RemotionRenderError(
            f"Could not measure luma at {t:.2f}s: {_tail(proc.stderr)}"
        )
    return float(m.group(1))


def assert_not_black(video: Path, duration_s: float) -> list[float]:
    """Mean luma at start/mid/end; all ~black -> loud failure (headless
    Chromium renders <Video> black with no error)."""
    ts = [0.0, duration_s / 2, max(0.0, duration_s - 1.0 / FPS * 2)]
    lumas = [_mean_luma(video, t) for t in ts]
    if all(v < BLACK_LUMA_THRESHOLD for v in lumas):
        raise RemotionRenderError(
            f"Remotion output is black (mean luma {lumas} < {BLACK_LUMA_THRESHOLD}/255)"
        )
    return lumas


def render_remotion_segment(props: dict, template: str, out_path, run_id: str) -> dict:
    """Render one scene to a muted 1080x1920 MP4. Returns
    ``{path, duration_s, render_s, chunks}``; raises on any failure."""
    if template not in TEMPLATES:
        raise ValueError(f"unknown Remotion template {template!r}")
    binary = check_toolchain()
    total = int(props["durationInFrames"])
    if total < 1:
        raise RemotionRenderError("durationInFrames must be >= 1")
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_root = Path(
        os.getenv("REMOTION_TMPDIR") or Path.home() / "workspace" / "tmp_remotion"
    )
    tmp_root.mkdir(parents=True, exist_ok=True)
    chunk_timeout = float(os.getenv("REMOTION_CHUNK_TIMEOUT_S", DEFAULT_CHUNK_TIMEOUT_S))
    lock_wait = float(os.getenv("REMOTION_LOCK_WAIT_S", DEFAULT_LOCK_WAIT_S))

    lock = _acquire_lock(template, lock_wait, LOCK_POLL_S)
    work = tmp_root / f"seg_{run_id}_{os.getpid()}_{int(time.time() * 1000)}"
    try:
        work.mkdir(parents=True, exist_ok=True)
        props_file = work / "props.json"
        props_file.write_text(json.dumps(props), encoding="utf-8")
        env = {**os.environ, "TMPDIR": str(tmp_root)}
        started = time.perf_counter()
        chunks: list[Path] = []
        for n, a in enumerate(range(0, total, CHUNK_FRAMES)):
            b = min(a + CHUNK_FRAMES, total) - 1
            chunk = work / f"chunk_{n:03d}.mp4"
            cmd = [
                str(binary), "render", "src/index.ts", template, str(chunk),
                f"--frames={a}-{b}", "--concurrency=1", "--image-format=jpeg",
                "--muted", "--overwrite", f"--props={props_file}",
            ]
            try:
                proc = subprocess.run(
                    cmd, cwd=str(REMOTION_DIR), env=env,
                    capture_output=True, text=True, timeout=chunk_timeout,
                )
            except subprocess.TimeoutExpired as exc:
                raise RemotionRenderError(
                    f"Remotion chunk {n} (frames {a}-{b}) timed out after "
                    f"{chunk_timeout:.0f}s: {_tail(exc.stderr)}"
                ) from exc
            if proc.returncode != 0 or not chunk.exists():
                raise RemotionRenderError(
                    f"Remotion chunk {n} (frames {a}-{b}) failed "
                    f"(exit {proc.returncode}): {_tail(proc.stderr)}"
                )
            chunks.append(chunk)

        listing = work / "concat.txt"
        listing.write_text("".join(f"file '{c}'\n" for c in chunks), encoding="utf-8")
        tmp_out = work / "joined.mp4"
        cat = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0",
             "-i", str(listing), "-c", "copy", str(tmp_out)],
            capture_output=True, text=True, timeout=300,
        )
        if cat.returncode != 0 or not tmp_out.exists():
            raise RemotionRenderError(f"ffmpeg concat failed: {_tail(cat.stderr)}")
        duration_s = total / FPS
        assert_not_black(tmp_out, duration_s)
        shutil.move(str(tmp_out), str(out_path))
        return {
            "path": str(out_path),
            "duration_s": duration_s,
            "render_s": round(time.perf_counter() - started, 2),
            "chunks": len(chunks),
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)
        try:
            lock.unlink()
        except FileNotFoundError:
            pass
