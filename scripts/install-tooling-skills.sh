#!/usr/bin/env bash
# Pinned, idempotent installer for the agent tooling adopted in #146.
# Installs into .claude/skills/ and .claude/agents/ of the current repo/worktree.
# These are Claude Code tooling, NOT runtime deps; installed paths are gitignored.
# See docs/tooling-skills.md. To bump a pin, edit the variables below AND the doc.
set -euo pipefail

# ---- Pins -------------------------------------------------------------------
FFMPEG_SKILL_REPO="https://github.com/kajisho5/ffmpeg-skill.git"
FFMPEG_SKILL_TAG="v4.40.16"            # HEAD b94e605d6ed5
FFMPEG_SKILL_SHA="b94e605d6ed5"

REMOTION_SKILLS_REPO="https://github.com/remotion-dev/skills.git"
REMOTION_SKILLS_COMMIT="95b307d6c8b2"  # no tags upstream

REMOCN_REPO="https://github.com/Remocn/remocn.git"
REMOCN_COMMIT="dcb684f238c6"           # no tags upstream
# -----------------------------------------------------------------------------

ROOT="$(git rev-parse --show-toplevel)"
SKILLS="$ROOT/.claude/skills"
AGENTS="$ROOT/.claude/agents"
mkdir -p "$SKILLS" "$AGENTS"

# Temp clones live under .claude/, not /tmp: the VM's /tmp is a small tmpfs
# and a remocn checkout can overflow it.
TMP="$(mktemp -d "$ROOT/.claude/.tooling-tmp.XXXXXX")"
trap 'rm -rf "$TMP"' EXIT

# Shallow-fetch an exact commit (short or full SHA) into $2.
clone_commit() {
  local repo="$1" dest="$2" commit="$3"
  git init -q "$dest"
  git -C "$dest" remote add origin "$repo"
  if ! git -C "$dest" fetch -q --depth 1 origin "$commit" 2>/dev/null; then
    # Servers may reject abbreviated SHAs; fall back to a full fetch.
    git -C "$dest" fetch -q origin \
      || { echo "ERROR: cannot fetch $repo" >&2; exit 1; }
  fi
  git -C "$dest" checkout -q "$commit" \
    || { echo "ERROR: cannot check out $commit from $repo" >&2; exit 1; }
}

marker_ok() { [ -f "$1/.tooling-pin" ] && [ "$(cat "$1/.tooling-pin")" = "$2" ]; }

# 1. ffmpeg-skill (git clone at the tag; HEAD identifies the pin)
FF="$SKILLS/ffmpeg-skill"
if [ -d "$FF/.git" ] && [ "$(git -C "$FF" rev-parse --short=12 HEAD)" = "$FFMPEG_SKILL_SHA" ]; then
  echo "skip: ffmpeg-skill already at $FFMPEG_SKILL_TAG ($FFMPEG_SKILL_SHA)"
else
  echo "install: ffmpeg-skill $FFMPEG_SKILL_TAG (~120MB)"
  rm -rf "$FF"
  git clone -q --depth 1 --branch "$FFMPEG_SKILL_TAG" "$FFMPEG_SKILL_REPO" "$FF" \
    || { echo "ERROR: clone of ffmpeg-skill failed" >&2; exit 1; }
  got="$(git -C "$FF" rev-parse --short=12 HEAD)"
  [ "$got" = "$FFMPEG_SKILL_SHA" ] \
    || { echo "ERROR: ffmpeg-skill tag resolved to $got, expected $FFMPEG_SKILL_SHA" >&2; exit 1; }
fi

# 2. Official Remotion skills (copy skills/* at the pinned commit)
RM_MARK="$SKILLS/remotion-best-practices"
if marker_ok "$RM_MARK" "$REMOTION_SKILLS_COMMIT"; then
  echo "skip: remotion skills already at $REMOTION_SKILLS_COMMIT"
else
  echo "install: remotion skills @ $REMOTION_SKILLS_COMMIT"
  clone_commit "$REMOTION_SKILLS_REPO" "$TMP/remotion-skills" "$REMOTION_SKILLS_COMMIT"
  n=0
  for d in "$TMP"/remotion-skills/skills/*/; do
    name="$(basename "$d")"
    rm -rf "$SKILLS/$name"
    cp -R "$d" "$SKILLS/$name"
    n=$((n + 1))
  done
  [ "$n" -gt 0 ] || { echo "ERROR: no skills found in remotion-dev/skills" >&2; exit 1; }
  echo "$REMOTION_SKILLS_COMMIT" > "$RM_MARK/.tooling-pin"
  echo "  copied $n skills"
fi

# 3. Remocn skill + scene-reviewer agent (NOT the generic-named workflow skills)
RC="$SKILLS/remocn"
if marker_ok "$RC" "$REMOCN_COMMIT" && [ -f "$AGENTS/scene-reviewer.md" ]; then
  echo "skip: remocn already at $REMOCN_COMMIT"
else
  echo "install: remocn skill + scene-reviewer @ $REMOCN_COMMIT"
  clone_commit "$REMOCN_REPO" "$TMP/remocn" "$REMOCN_COMMIT"
  rm -rf "$RC"
  cp -R "$TMP/remocn/plugins/remocn/skills/remocn" "$RC"
  cp "$TMP/remocn/plugins/remocn/agents/scene-reviewer.md" "$AGENTS/scene-reviewer.md"
  echo "$REMOCN_COMMIT" > "$RC/.tooling-pin"
fi

echo "done: tooling skills installed under $ROOT/.claude (gitignored)"
