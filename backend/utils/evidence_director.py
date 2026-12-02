"""Evidence Director — Gate 3, ThreadAngle 2.0 Phase 2.

Input: the claim list (from :mod:`utils.story_analyzer`). Output:
per claim ``{evidence_required, on_screen_source, verdict}`` plus
the claim itself, unchanged.

NO web browsing in Phase 2 — no search integration exists in the
repo, so this module cannot verify that a study exists. It checks
claims against the sources supplied in the input and marks the rest.
An ``unverifiable`` claim is shown in the Shot Plan with a flag, and
the USER chooses: supply a source, soften the wording, or cut the
claim. The engine NEVER cuts silently and NEVER fabricates a
citation — the same rule that governs Lawyer Sewa citations: a
source string that was not supplied is a defect, not a feature.

Verdicts:
  * ``sourced`` — the claim carries a supplied source; the source
    must appear on screen.
  * ``needs-source`` — a checkable fact/stat/test-result with no
    supplied source; the user must supply one before render.
  * ``unverifiable-cut-candidate`` — a claim that cannot be sourced
    as stated (an unsourced opinion, or an absolute/superlative
    assertion with no source). It stays in the plan, flagged — the
    user decides its fate; this module never removes it.

Pure function: no provider call, no I/O. Every input claim appears
in the output, in order, with its flag.
"""
from __future__ import annotations

import re

VERDICTS: tuple[str, ...] = (
    "sourced",
    "needs-source",
    "unverifiable-cut-candidate",
)

#: User choices for a flagged claim — the engine proposes them, the
#: user decides. There is no fourth option (no silent cut, no silent
#: soften, no invented citation).
USER_OPTIONS: tuple[str, ...] = (
    "supply a source",
    "soften the wording",
    "cut the claim",
)

#: Assertions that cannot be sourced as stated: absolutes and
#: superlatives with no source behind them. An unsourced opinion is
#: in the same boat — a judgement is not evidence.
_UNVERIFIABLE_RE = re.compile(
    r"(\b(always|never|everyone|nobody|all|none|proves?|proof|cures?|"
    r"guarantees?|best|worst|most|greatest|perfect|impossible)\b"
    r"|\bno (one|body)\b)",
    re.IGNORECASE,
)


def direct_evidence(
    claims: list[dict], sources: list[str] | None = None
) -> list[dict]:
    """Direct the evidence for each claim. ``sources`` is accepted so
    a caller can pass the supplied list explicitly; the claim's own
    ``source`` field (set by the Story Analyzer from those same
    sources) is authoritative — a claim with ``source: None`` never
    gains a source here, whatever else is passed in.

    Returns one entry per input claim, in input order — no claim is
    ever dropped, whatever its verdict.
    """
    _ = list(sources or [])  # accepted for the explicit-source call
    # shape; the claim's own source field is authoritative.
    directed: list[dict] = []
    for claim in claims or []:
        claim = dict(claim or {})
        text = str(claim.get("text") or "")
        claim_type = str(claim.get("type") or "")
        source = claim.get("source")  # None unless supplied upstream
        status = str(claim.get("status") or "needs-source")

        if source and status == "sourced":
            verdict = "sourced"
            evidence_required = f"Show the source on screen: {source}"
            on_screen_source = True
        elif claim_type == "opinion" or _UNVERIFIABLE_RE.search(text):
            verdict = "unverifiable-cut-candidate"
            evidence_required = (
                "No source supplied and the claim cannot be sourced "
                "as stated — the user must supply a source, soften "
                "the wording, or cut the claim."
            )
            on_screen_source = False
        else:
            verdict = "needs-source"
            evidence_required = (
                "Supply a source for this claim before render; the "
                "source must appear on screen."
            )
            on_screen_source = True

        directed.append(
            {
                "claim_text": text,
                "type": claim_type,
                "source": source,
                "status": status,
                "evidence_required": evidence_required,
                "on_screen_source": on_screen_source,
                "verdict": verdict,
                "flagged": verdict != "sourced",
                "user_options": list(USER_OPTIONS),
                "beat_role": claim.get("beat_role"),
                "beat_idx": claim.get("beat_idx"),
            }
        )
    return directed


def all_sourced_or_flagged(evidence: list[dict]) -> bool:
    """Gate 3 pass-criteria helper: every claim is either sourced or
    carries an explicit flag for the user. True when no claim is
    unaccounted for — i.e. the list is non-empty only if every entry
    has a verdict, and every non-sourced entry is flagged."""
    for entry in evidence or []:
        if entry.get("verdict") not in VERDICTS:
            return False
        if entry.get("verdict") != "sourced" and not entry.get("flagged"):
            return False
    return True
