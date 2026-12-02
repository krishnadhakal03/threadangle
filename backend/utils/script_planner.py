"""Script + retention planner — Gate 2, ThreadAngle 2.0 Phase 2.

Input: topic + picked hook (+ optional user script seed). Output:
beats ``[{role, text, target_seconds, measured_seconds_estimate}]``
with retention-curve checkpoints (0–3s hook lands; mid-video
tension/struggle; result reveal in the last 3s; loop dare ending).

Duration math uses the MEASURED calibration constants
(``utils.tts_calibration``): per-beat duration = words in the beat ÷
measured WPM, chars/sec as a cross-check (if the two disagree by
>15% on a beat, the words-based figure wins and the disagreement is
logged — see ``estimate_seconds``). Beat durations sum to the planned
total; if |estimate − requested| > 10%, the planner trims or extends
the lowest-priority beat and REPORTS the adjustment in the plan —
never silently.

One Claude Haiku call for the script draft, same model and prompt
pattern as ``generate_video_plan()`` (``utils/ai.py:283``) — this
planner has its own prompt here; it does NOT replace
``generate_video_plan`` and ``POST /video/plan`` stays untouched.

Format is a config, not code: ``backend/formats/*.json``. The loader
is generic, so a second format is a new JSON file, not a new pipeline.
"""
from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path

from utils import tts_calibration
from utils.hook_engine import anthropic_cost_usd
from utils.tts_calibration import estimate_seconds, get_calibration

logger = logging.getLogger(__name__)

# Same model + call shape as hook_generator.py / generate_video_plan().
SCRIPT_MODEL = "claude-haiku-4-5-20251001"
SCRIPT_MAX_TOKENS = 2000

#: Roles a beat may carry (plan §Gate 2). A format maps its stages
#: onto these four roles.
BEAT_ROLES: tuple[str, ...] = ("hook", "tension", "payoff", "loop")

#: |estimate − requested| above this fraction of the request triggers
#: a trim/extend of the lowest-priority beat (plan §Gate 2).
ADJUSTMENT_THRESHOLD_PCT: float = 10.0

#: A beat is never trimmed below this many seconds.
MIN_BEAT_SECONDS: float = 2.0

FORMATS_DIR = Path(__file__).resolve().parents[1] / "formats"
DEFAULT_FORMAT = "bodytruth_test"
DEFAULT_TARGET_SECONDS = 30


class ScriptParseError(ValueError):
    """The model returned output that is not a usable script."""


class ScriptGenerationError(RuntimeError):
    """The Claude call itself failed (auth, rate limit, network, …)."""


# ── Format loading (generic — a new format is a new JSON file) ──────────────

def load_format(name: str = DEFAULT_FORMAT) -> dict:
    """Load ``backend/formats/<name>.json`` and validate its shape.

    Raises FileNotFoundError for an unknown format and ValueError for
    a malformed one — a bad format fails at load time, never mid-plan.
    """
    safe_name = re.sub(r"[^A-Za-z0-9_-]", "", name or "")
    if not safe_name or safe_name != name:
        raise ValueError(f"Invalid format name: {name!r}")
    path = FORMATS_DIR / f"{safe_name}.json"
    if not path.exists():
        raise FileNotFoundError(f"Unknown script format: {name!r}")
    with open(path, encoding="utf-8") as fh:
        config = json.load(fh)
    if not isinstance(config, dict) or not isinstance(config.get("beats"), list):
        raise ValueError(f"Format {name!r} has no 'beats' list.")
    if not config["beats"]:
        raise ValueError(f"Format {name!r} has an empty 'beats' list.")
    for beat in config["beats"]:
        if beat.get("role") not in BEAT_ROLES:
            raise ValueError(
                f"Format {name!r} beat role {beat.get('role')!r} is not "
                f"one of {BEAT_ROLES}."
            )
        if not str(beat.get("instruction") or "").strip():
            raise ValueError(
                f"Format {name!r} beat {beat.get('role')!r} has no "
                "instruction."
            )
        if float(beat.get("target_seconds") or 0) <= 0:
            raise ValueError(
                f"Format {name!r} beat {beat.get('role')!r} has no "
                "positive target_seconds."
            )
    if not isinstance(config.get("trim_priority"), list) or not config[
        "trim_priority"
    ]:
        raise ValueError(f"Format {name!r} has no 'trim_priority' list.")
    return config


# ── Claude generation (one Haiku call per script) ───────────────────────────

def build_script_prompt(
    topic: str,
    hook_text: str,
    format_cfg: dict,
    script_seed: str | None,
    target_seconds: int,
) -> str:
    """The script-draft prompt: format beats + picked hook + pacing."""
    beat_lines = "\n".join(
        f"- {beat['label']} ({beat['role']}, ~{beat['target_seconds']}s): "
        f"{beat['instruction']}"
        for beat in format_cfg["beats"]
    )
    seed_block = (
        f"\nUSER SCRIPT SEED (keep its facts and wording where they fit):\n"
        f"{script_seed.strip()}\n"
        if script_seed and script_seed.strip()
        else ""
    )
    return f"""You are a YouTube Shorts script writer for BodyTruth — a channel about real human-body tests and science. Write the spoken narration for a {target_seconds}-second Short about this topic.

TOPIC: {topic}
PICKED HOOK (the first beat must say this hook, verbatim, as its opening line): {hook_text}
{seed_block}
FORMAT — {format_cfg.get("display_name", format_cfg.get("name", ""))}: {format_cfg.get("description", "")}
Write one beat per stage, in this order:
{beat_lines}

RULES:
- Return ONLY valid JSON (no markdown fences, no explanation):
{{"beats": [{{"role": "hook", "text": "..."}}, {{"role": "tension", "text": "..."}}]}}
- One beat per format stage, same order, same roles. No extra beats.
- Plain speakable words only. No bracketed labels like [HOOK], no hashtags, no emojis, no stage directions.
- The hook beat opens with the picked hook verbatim, then at most one short sentence.
- The payoff beat reveals the result — hold the number/outcome until this beat. Never reveal it earlier.
- The loop beat ends with a dare ("Try it now…", "Comment your number…") so the video loops.
- Never invent a study, a percentage, or a medical claim. If the seed gives no number, write no number.
- Total spoken words should fit ~{target_seconds} seconds at {tts_calibration.WPM_MEDIAN:.0f} words per minute (about {round(target_seconds * tts_calibration.WPM_MEDIAN / 60)} words total)."""


def parse_script_response(text: str, format_cfg: dict) -> list[dict]:
    """Parse the model's JSON into validated beats.

    Raises :class:`ScriptParseError` on anything unusable — malformed
    JSON, the wrong shape, a wrong beat count, an unknown role, or a
    beat with no text. Never a silent partial script.
    """
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-zA-Z]*\n?", "", raw)
        raw = re.sub(r"\n?```$", "", raw).strip()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ScriptParseError(
            f"Script generation returned invalid JSON: {exc}"
        ) from exc
    if not isinstance(data, dict) or not isinstance(data.get("beats"), list):
        raise ScriptParseError(
            "Script generation returned JSON without a 'beats' list."
        )
    expected_roles = [beat["role"] for beat in format_cfg["beats"]]
    raw_beats = data["beats"]
    if len(raw_beats) != len(expected_roles):
        raise ScriptParseError(
            f"Script generation returned {len(raw_beats)} beats, "
            f"expected {len(expected_roles)}."
        )
    beats: list[dict] = []
    for idx, (item, expected_role) in enumerate(zip(raw_beats, expected_roles)):
        if not isinstance(item, dict):
            raise ScriptParseError(f"Beat {idx + 1} is not an object.")
        role = str(item.get("role") or "").strip().lower()
        if role != expected_role:
            raise ScriptParseError(
                f"Beat {idx + 1} has role {role!r}, expected "
                f"{expected_role!r}."
            )
        beat_text = str(item.get("text") or "").strip()
        if not beat_text:
            raise ScriptParseError(f"Beat {idx + 1} has no text.")
        beats.append({"role": role, "text": beat_text})
    return beats


def planned_cost_usd(prompt: str, max_tokens: int = SCRIPT_MAX_TOKENS) -> tuple[int, float]:
    """Planned cost BEFORE the call: input tokens estimated at ~4
    chars/token (documented estimate) plus the full ``max_tokens``
    output budget as the worst case."""
    input_tokens = max(1, len(prompt) // 4)
    planned_tokens = input_tokens + max_tokens
    return planned_tokens, anthropic_cost_usd(input_tokens, max_tokens)


async def generate_script_with_claude(
    topic: str,
    hook_text: str,
    format_cfg: dict,
    script_seed: str | None = None,
    target_seconds: int = DEFAULT_TARGET_SECONDS,
    client=None,
) -> tuple[list[dict], dict]:
    """One Haiku call for a script draft. Returns (beats, usage).

    ``usage`` is ``{"input_tokens": int, "output_tokens": int}`` from
    the response, for the cost ledger. ``client`` is injectable for
    tests; when omitted, an ``AsyncAnthropic`` client is built from
    ``ANTHROPIC_API_KEY``.
    """
    api_key = os.getenv("ANTHROPIC_API_KEY")
    if client is None and not api_key:
        raise ScriptGenerationError(
            "ANTHROPIC_API_KEY is not configured — script generation "
            "needs a Claude key (or use dry-run)."
        )
    prompt = build_script_prompt(
        topic, hook_text, format_cfg, script_seed, target_seconds
    )
    if client is None:
        from anthropic import AsyncAnthropic

        client = AsyncAnthropic(api_key=api_key)
    try:
        response = await client.messages.create(
            model=SCRIPT_MODEL,
            max_tokens=SCRIPT_MAX_TOKENS,
            messages=[{"role": "user", "content": prompt}],
        )
    except Exception as exc:
        raise ScriptGenerationError(
            f"Claude script generation failed: {exc}"
        ) from exc
    try:
        text = response.content[0].text.strip()
    except (AttributeError, IndexError, KeyError) as exc:
        raise ScriptParseError(
            "Claude script generation returned an empty response."
        ) from exc
    beats = parse_script_response(text, format_cfg)
    usage = getattr(response, "usage", None)
    usage_dict = {
        "input_tokens": int(getattr(usage, "input_tokens", 0) or 0),
        "output_tokens": int(getattr(usage, "output_tokens", 0) or 0),
    }
    return beats, usage_dict


# ── Dry-run (no Claude call — genuinely free) ───────────────────────────────

def generate_dry_run_script(
    topic: str, hook_text: str, format_cfg: dict
) -> list[dict]:
    """Deterministic template script from the format's templates, with
    the picked hook as the hook beat. No provider call is made."""
    templates = format_cfg.get("dry_run_templates") or {}
    test_name = topic.strip()
    beats = []
    for beat in format_cfg["beats"]:
        if beat["role"] == "hook":
            text = hook_text.strip()
        else:
            template = templates.get(beat["role"]) or templates.get(
                beat.get("label", ""), ""
            )
            text = template.format(topic=test_name, hook=hook_text.strip())
        beats.append({"role": beat["role"], "text": text})
    return beats


# ── Duration planning (pure functions — unit-testable) ──────────────────────

def estimate_beats(beats: list[dict], format_cfg: dict) -> list[dict]:
    """Attach measured duration estimates + targets to raw beats."""
    estimated = []
    for raw_beat, format_beat in zip(beats, format_cfg["beats"]):
        est = estimate_seconds(raw_beat["text"])
        estimated.append(
            {
                "role": raw_beat["role"],
                "label": format_beat.get("label", raw_beat["role"]),
                "text": raw_beat["text"],
                "target_seconds": float(format_beat["target_seconds"]),
                "measured_seconds_estimate": est.seconds,
                "words": est.words,
                "chars": est.chars,
                "words_seconds": est.words_seconds,
                "chars_seconds": est.chars_seconds,
                "cross_check_failed": est.cross_check_failed,
                "disagreement_pct": est.disagreement_pct,
            }
        )
    return estimated


def _lowest_priority_beat_idx(beats: list[dict], format_cfg: dict) -> int:
    """Index of the beat to trim/extend: the first role in the
    format's ``trim_priority`` that has a beat; among beats of that
    role, the longest one."""
    priority = format_cfg.get("trim_priority") or ["tension"]
    for role in priority:
        candidates = [
            idx for idx, beat in enumerate(beats) if beat["role"] == role
        ]
        if candidates:
            return max(
                candidates,
                key=lambda idx: beats[idx]["measured_seconds_estimate"],
            )
    return max(
        range(len(beats)),
        key=lambda idx: beats[idx]["measured_seconds_estimate"],
    )


def _trim_text_to_seconds(text: str, target_seconds: float) -> tuple[str, int]:
    """Shorten ``text`` to fit ``target_seconds`` at the calibrated
    rate. Drops whole trailing sentences first, then trailing words,
    never below 4 words. Returns (new text, words removed)."""
    from utils.tts_calibration import count_words

    target_words = max(4, int(target_seconds * tts_calibration.WPM_MEDIAN / 60))
    words = count_words(text)
    if words <= target_words:
        return text, 0
    sentences = [
        s.strip()
        for s in re.split(r"(?<=[.!?])\s+", text.strip())
        if s.strip()
    ]
    removed = 0
    while len(sentences) > 1 and count_words(" ".join(sentences)) > target_words:
        dropped = sentences.pop()
        removed += count_words(dropped)
    current = " ".join(sentences)
    tokens = current.split()
    while count_words(current) > target_words and len(tokens) > 4:
        tokens.pop()
        current = " ".join(tokens)
    removed = words - count_words(current)
    return current, removed


def _retention_checkpoints(beats: list[dict], total_seconds: float) -> list[dict]:
    """Retention-curve checkpoints, each with its actual measured
    timing and whether the bar was met. These describe the plan's own
    structure — never a prediction of YouTube performance."""
    checkpoints: list[dict] = []
    hook = next((b for b in beats if b["role"] == "hook"), None)
    if hook is not None:
        checkpoints.append(
            {
                "name": "hook_lands",
                "description": "Hook lands in the first 3 seconds.",
                "at_seconds": hook["end_s"],
                "met": hook["end_s"] <= 3.5,
            }
        )
    tensions = [b for b in beats if b["role"] == "tension"]
    if tensions:
        mid = tensions[len(tensions) // 2]
        midpoint = (mid["start_s"] + mid["end_s"]) / 2
        checkpoints.append(
            {
                "name": "tension_mid",
                "description": "Mid-video tension/struggle beat.",
                "at_seconds": round(midpoint, 3),
                "met": 0.25 * total_seconds <= midpoint <= 0.75 * total_seconds,
            }
        )
    payoff = next((b for b in beats if b["role"] == "payoff"), None)
    loop = next((b for b in beats if b["role"] == "loop"), None)
    if payoff is not None:
        checkpoints.append(
            {
                "name": "result_reveal_last_3s",
                "description": "Result reveal in the last 3 seconds "
                "before the loop dare.",
                "at_seconds": payoff["start_s"],
                "met": payoff["start_s"] >= 0.6 * total_seconds,
            }
        )
    if loop is not None:
        checkpoints.append(
            {
                "name": "loop_dare_ending",
                "description": "Loop dare ending — the video loops on a dare.",
                "at_seconds": loop["start_s"],
                "met": loop is beats[-1],
            }
        )
    return checkpoints


def _stamp_timings(beats: list[dict]) -> float:
    """Cumulative start/end seconds per beat; returns the total."""
    cursor = 0.0
    for beat in beats:
        beat["start_s"] = round(cursor, 3)
        cursor += beat["measured_seconds_estimate"]
        beat["end_s"] = round(cursor, 3)
    return round(cursor, 3)


def build_plan(
    topic: str,
    hook_text: str,
    beats: list[dict],
    format_cfg: dict,
    target_seconds: int = DEFAULT_TARGET_SECONDS,
) -> dict:
    """Turn raw beats into a full plan: estimates, total, adjustments,
    retention checkpoints, calibration provenance.

    If |estimate − requested| > 10%, the lowest-priority beat is
    trimmed (over) or extended (under) and the adjustment is REPORTED
    in ``adjustments`` — never silently. A beat is never trimmed below
    its format ``min_seconds`` (default 2s); if the plan is still over
    after trimming to the floor, the remaining overage is reported as
    a second adjustment entry.
    """
    estimated = estimate_beats(beats, format_cfg)
    total = _stamp_timings(estimated)
    adjustments: list[dict] = []
    deviation_pct = (
        abs(total - target_seconds) / target_seconds * 100.0
        if target_seconds > 0
        else 0.0
    )

    if deviation_pct > ADJUSTMENT_THRESHOLD_PCT:
        idx = _lowest_priority_beat_idx(estimated, format_cfg)
        beat = estimated[idx]
        floor = max(
            MIN_BEAT_SECONDS,
            float(
                format_cfg["beats"][idx].get(
                    "min_seconds", MIN_BEAT_SECONDS
                )
            ),
        )
        if total > target_seconds:
            # Over-long: trim the lowest-priority beat toward the
            # overage, stopping at its floor.
            seconds_before = beat["measured_seconds_estimate"]
            trim_target = max(
                floor, seconds_before - (total - target_seconds)
            )
            new_text, words_removed = _trim_text_to_seconds(
                beat["text"], trim_target
            )
            beat["text"] = new_text
            est = estimate_seconds(new_text)
            beat.update(
                {
                    "measured_seconds_estimate": est.seconds,
                    "words": est.words,
                    "chars": est.chars,
                    "words_seconds": est.words_seconds,
                    "chars_seconds": est.chars_seconds,
                    "cross_check_failed": est.cross_check_failed,
                    "disagreement_pct": est.disagreement_pct,
                }
            )
            total = _stamp_timings(estimated)
            adjustments.append(
                {
                    "type": "trimmed",
                    "beat_role": beat["role"],
                    "beat_label": beat["label"],
                    "beat_idx": idx,
                    "words_removed": words_removed,
                    "seconds_before": seconds_before,
                    "seconds_after": beat["measured_seconds_estimate"],
                    "reason": (
                        f"Draft estimated {seconds_before:.1f}s for this "
                        f"beat and the plan ran over the requested "
                        f"{target_seconds}s; trimmed the lowest-priority "
                        f"beat ({beat['label']})."
                    ),
                }
            )
            if total > target_seconds * 1.10:
                adjustments.append(
                    {
                        "type": "trim_overflow",
                        "beat_role": beat["role"],
                        "beat_label": beat["label"],
                        "beat_idx": idx,
                        "words_removed": 0,
                        "seconds_before": total,
                        "seconds_after": total,
                        "reason": (
                            f"Plan is still {total:.1f}s after trimming "
                            f"the {beat['label']} beat to its "
                            f"{floor:.0f}s floor — over the requested "
                            f"{target_seconds}s by more than 10%. Shorten "
                            "another beat or raise the target."
                        ),
                    }
                )
        else:
            # Under-long: extend the lowest-priority beat with the
            # format's extend line, up to 3 times.
            seconds_before = beat["measured_seconds_estimate"]
            extend_lines = format_cfg.get("extend_lines") or {}
            line = extend_lines.get(beat["role"]) or extend_lines.get(
                beat["label"], ""
            )
            added = 0
            for _ in range(3):
                if not line or total >= target_seconds * 0.90:
                    break
                beat["text"] = f"{beat['text'].rstrip()} {line}"
                est = estimate_seconds(beat["text"])
                beat.update(
                    {
                        "measured_seconds_estimate": est.seconds,
                        "words": est.words,
                        "chars": est.chars,
                        "words_seconds": est.words_seconds,
                        "chars_seconds": est.chars_seconds,
                        "cross_check_failed": est.cross_check_failed,
                        "disagreement_pct": est.disagreement_pct,
                    }
                )
                total = _stamp_timings(estimated)
                added += 1
            adjustments.append(
                {
                    "type": "extended",
                    "beat_role": beat["role"],
                    "beat_label": beat["label"],
                    "beat_idx": idx,
                    "words_removed": 0,
                    "seconds_before": seconds_before,
                    "seconds_after": beat["measured_seconds_estimate"],
                    "reason": (
                        f"Draft estimated {total:.1f}s against a "
                        f"requested {target_seconds}s; extended the "
                        f"lowest-priority beat ({beat['label']}) with "
                        f"the format's extend line ×{added}."
                        if added
                        else (
                            f"Draft estimated {total:.1f}s against a "
                            f"requested {target_seconds}s; no extend "
                            "line is defined for the lowest-priority "
                            f"beat, so the plan stays short."
                        )
                    ),
                }
            )

    return {
        "topic": topic,
        "hook_text": hook_text,
        "format": format_cfg.get("name", DEFAULT_FORMAT),
        "target_seconds": target_seconds,
        "total_seconds": total,
        "beats": estimated,
        "adjustments": adjustments,
        "retention_checkpoints": _retention_checkpoints(estimated, total),
        "calibration": get_calibration(),
    }
