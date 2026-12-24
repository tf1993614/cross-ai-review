#!/usr/bin/env bash
set -euo pipefail

# Cross-AI Review Installer (Linux/POSIX)
# Creates idempotent symlinks from ~/cross-ai-review/skills/cross-ai-review into
# Antigravity, Claude Code, and Codex global skill folders.
# Never overwrites real directories or symlinks pointing elsewhere.

usage() {
  cat <<'EOF'
Usage: install.sh [--check | --uninstall]

Default (no flags): Create idempotent symlinks for Antigravity, Claude Code, and Codex.
  Refuses to overwrite any existing real directory or foreign symlink.
--check:     Verify symlink health, Python >= 3.11, CLI versions, attestations, and global hook/MCP notices.
--uninstall: Remove only symlinks pointing directly to this repository's skill directory.
EOF
}

SEEN_CHECK=0
SEEN_UNINSTALL=0
SHOW_HELP=0
for arg in "$@"; do
  case "$arg" in
    --check)
      SEEN_CHECK=1
      ;;
    --uninstall)
      SEEN_UNINSTALL=1
      ;;
    -h|--help)
      SHOW_HELP=1
      ;;
    *)
      echo "ERROR: Unknown option '$arg'. Supported: --check, --uninstall, --help" >&2
      exit 1
      ;;
  esac
done

if [ "$SEEN_CHECK" -eq 1 ] && [ "$SEEN_UNINSTALL" -eq 1 ]; then
  echo "ERROR: Conflicting mode flags: --check and --uninstall cannot be combined." >&2
  exit 1
fi

if [ "$SHOW_HELP" -eq 1 ]; then
  usage
  exit 0
fi

if [ "$SEEN_CHECK" -eq 1 ]; then
  MODE="check"
elif [ "$SEEN_UNINSTALL" -eq 1 ]; then
  MODE="uninstall"
else
  MODE="install"
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
SKILL_SRC="${SCRIPT_DIR}/skills/cross-ai-review"
CACHE_DIR="${CROSS_AI_REVIEW_CACHE_DIR:-$HOME/.cache/cross-ai-review}"

if [ ! -f "$SKILL_SRC/SKILL.md" ] || [ ! -f "$SKILL_SRC/scripts/review.py" ]; then
  echo "ERROR: Skill source missing under $SKILL_SRC" >&2
  exit 1
fi

TARGETS=(
  "$HOME/.gemini/config/skills/cross-ai-review"
  "$HOME/.claude/skills/cross-ai-review"
  "$HOME/.codex/skills/cross-ai-review"
)

resolve_path() {
  python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$1"
}

find_codex_bin() {
  if command -v codex >/dev/null 2>&1; then
    command -v codex
    return 0
  fi
  python3 - <<'PY'
import os, re
from pathlib import Path
nvm = Path.home() / ".nvm" / "versions" / "node"
if nvm.is_dir():
    cands = []
    for d in nvm.iterdir():
        b = d / "bin" / "codex"
        if b.is_file() and os.access(b, os.X_OK):
            nums = tuple(int(x) for x in re.findall(r"\d+", d.name)) or (0,)
            cands.append((nums, str(b)))
    if cands:
        cands.sort(reverse=True)
        print(cands[0][1])
PY
}

do_install() {
  local src_real
  src_real="$(resolve_path "$SKILL_SRC")"

  for target in "${TARGETS[@]}"; do
    local parent
    parent="$(dirname "$target")"
    mkdir -p "$parent"

    if [ -L "$target" ]; then
      local link_real
      link_real="$(resolve_path "$target")"
      if [ "$link_real" = "$src_real" ]; then
        echo "OK (already linked): $target -> $SKILL_SRC"
      else
        echo "ERROR: Refusing to overwrite foreign symlink at $target (points to $link_real)." >&2
        echo "Inspect and remove it manually if you want to link $SKILL_SRC instead." >&2
        exit 1
      fi
    elif [ -e "$target" ]; then
      echo "ERROR: Refusing to overwrite existing non-symlink path at $target." >&2
      echo "Inspect, back up, or remove it manually before running install.sh." >&2
      exit 1
    else
      ln -s "$SKILL_SRC" "$target"
      echo "LINKED: $target -> $SKILL_SRC"
    fi
  done

  if [ ! -x "$SKILL_SRC/scripts/review.py" ]; then
    chmod +x "$SKILL_SRC/scripts/review.py"
  fi
  echo "Install complete. Run '$0 --check' to verify environment readiness."
}

do_uninstall() {
  local src_real
  src_real="$(resolve_path "$SKILL_SRC")"

  for target in "${TARGETS[@]}"; do
    if [ -L "$target" ]; then
      local link_real
      link_real="$(resolve_path "$target")"
      if [ "$link_real" = "$src_real" ]; then
        rm "$target"
        echo "REMOVED: $target"
      else
        echo "SKIPPED (foreign symlink): $target -> $link_real"
      fi
    elif [ -e "$target" ]; then
      echo "SKIPPED (not a symlink): $target"
    else
      echo "ABSENT: $target"
    fi
  done
}

do_check() {
  local failures=0
  local src_real
  src_real="$(resolve_path "$SKILL_SRC")"

  echo "=== Symlinks ==="
  for target in "${TARGETS[@]}"; do
    if [ -L "$target" ]; then
      local link_real
      link_real="$(resolve_path "$target")"
      if [ "$link_real" = "$src_real" ] && [ -f "$target/SKILL.md" ]; then
        echo "OK: $target -> $SKILL_SRC"
      else
        echo "FAIL: $target points to $link_real (expected $src_real)" >&2
        failures=$((failures + 1))
      fi
    else
      echo "FAIL: Missing or non-symlink at $target" >&2
      failures=$((failures + 1))
    fi
  done

  echo ""
  echo "=== Runtime Dependencies ==="
  if command -v python3 >/dev/null 2>&1; then
    local py_ver
    py_ver="$(python3 --version 2>&1)"
    if python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'; then
      echo "OK: $py_ver"
    else
      echo "FAIL: $py_ver (requires Python >= 3.11)" >&2
      failures=$((failures + 1))
    fi
  else
    echo "FAIL: python3 not found" >&2
    failures=$((failures + 1))
  fi

  if [ -x "$SKILL_SRC/scripts/review.py" ]; then
    echo "OK: $SKILL_SRC/scripts/review.py is executable"
  else
    echo "FAIL: $SKILL_SRC/scripts/review.py is not executable" >&2
    failures=$((failures + 1))
  fi

  echo ""
  echo "=== Reviewer CLIs & Version Attestations ==="
  local codex_bin claude_bin agy_bin
  codex_bin="$(find_codex_bin || true)"
  claude_bin="$(command -v claude || true)"
  agy_bin="$(command -v agy || true)"

  python3 - "$CACHE_DIR" "$codex_bin" "$claude_bin" "$agy_bin" <<'PY'
import json, subprocess, sys
from pathlib import Path

cache_dir = Path(sys.argv[1]).expanduser()
attest_file = cache_dir / "verified_backends.json"
attest = {}
if attest_file.is_file():
    try:
        attest = json.loads(attest_file.read_text(encoding="utf-8"))
    except Exception:
        attest = {}

for name, bpath in (("codex", sys.argv[2]), ("claude", sys.argv[3]), ("agy", sys.argv[4])):
    if not bpath:
        print(f"MISSING: {name} CLI not found")
        continue
    try:
        out = subprocess.run([bpath, "--version"], capture_output=True, text=True, timeout=10, check=False)
        ver = (out.stdout or out.stderr or "").strip().splitlines()[0].strip()
    except Exception as exc:
        ver = f"error: {exc}"
    rec = attest.get(name) if isinstance(attest, dict) else None
    if isinstance(rec, dict) and rec.get("smoke_passed") is True and rec.get("cli_version") == ver:
        status = f"ATTESTED ({rec.get('verified_at')})"
    elif isinstance(rec, dict) and rec.get("smoke_passed") is True:
        status = f"STALE_ATTESTATION (attested {rec.get('cli_version')}, current {ver})"
    else:
        status = "UNATTESTED (run smoke_test.py)"
    print(f"{name}: {bpath} | version={ver} | {status}")
PY

  if [ -n "$claude_bin" ]; then
    local auth_out
    auth_out="$("$claude_bin" auth status 2>&1 || true)"
    echo "claude auth status: $(echo "$auth_out" | tr '\n' ' ' | sed 's/  */ /g')"
  fi

  echo ""
  echo "=== Global Hooks & MCP Notices (Note: per-workspace hooks cannot be inspected statically) ==="
  if [ -f "$HOME/.claude/settings.json" ]; then
    echo "Claude user settings present (~/.claude/settings.json): default mode keeps user hooks/IP-Guard via --setting-sources user; pass --isolated to skip them."
  fi
  if [ -f "$HOME/.gemini/config/hooks.json" ]; then
    echo "NOTICE: Antigravity global hooks (~/.gemini/config/hooks.json) present."
  fi
  if [ -s "$HOME/.gemini/config/mcp_config.json" ]; then
    echo "NOTICE: Antigravity global MCP config (~/.gemini/config/mcp_config.json) is non-empty."
  else
    echo "Antigravity global MCP config: empty/absent"
  fi
  if [ -n "$codex_bin" ]; then
    local mcp_out
    mcp_out="$("$codex_bin" mcp list 2>&1 || true)"
    echo "Codex MCP list: $(echo "$mcp_out" | head -n 2 | tr '\n' ' ')"
  fi

  if [ "$failures" -gt 0 ]; then
    echo ""
    echo "Check FAILED with $failures error(s)." >&2
    exit 1
  fi
  echo ""
  echo "Check PASSED."
}

case "$MODE" in
  install) do_install ;;
  uninstall) do_uninstall ;;
  check) do_check ;;
esac
