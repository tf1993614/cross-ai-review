# cross-ai-review

Portable **Linux/POSIX** cross-agent Skill and zero-dependency Python 3.11+ CLI for running independent, read-only reviews of plans, code diffs, and proposals across **Antigravity (`agy`)**, **Claude Code (`claude`)**, and **Codex (`codex`)**.

## Features

- **Workspace Hygiene**: Proposals pass via `stdin` or an external temp `--input-file`. Runs, prompts, responses, logs, and `meta.json` archive under `~/.cache/cross-ai-review/` (`0o700` dirs / `0o600` files); `--cache-dir` inside the target Git repository is refused.
- **Deterministic Auto Routing + Version Gate**:
  - `agy` → `codex`, `claude` → `codex`, `codex` → `claude` (`agy` is explicit-only via `--reviewer agy`).
  - `--reviewer auto` requires a matching CLI version attestation in `~/.cache/cross-ai-review/verified_backends.json` written by `tests/smoke_test.py`.
- **4-State Result Validation**: Separates `execution_ok`, `review_valid` (`valid` | `suspect` | `invalid`), `repo_verification` (`observed_tool_read` | `unverified`), and `resumable`.
- **Hardened `code` Mode Git Collector**: Neutralizes `core.fsmonitor`, `diff.external`, `textconv`, and `.gitattributes` `filter.*.(clean|process|smudge|required)` drivers, runs with `GIT_OPTIONAL_LOCKS=0`, fails fast on operational Git errors while distinguishing genuine non-Git directories and unborn `HEAD` repositories, surfaces untracked files and submodules, and truncates safely on UTF-8 boundaries at 64 KiB (memory caveat: raw `git diff` stdout is buffered in memory before truncation; streaming capture is deferred).
- **Archive-Validated `--resume`**: Supports `latest` or `<run_id>`, locking concurrent resumptions per session and validating `cwd`, `mode`, Codex `profile`, and Claude `--isolated` consistency.

## Platform Requirements

- **Linux / POSIX only** (depends on `fcntl.flock`, POSIX process groups `os.killpg`, and POSIX symlinks).
- Python `>= 3.11` (stdlib only, no third-party packages).

## Installation

```bash
~/cross-ai-review/install.sh
~/cross-ai-review/install.sh --check
```

`install.sh` links `skills/cross-ai-review` into:
- `~/.gemini/config/skills/cross-ai-review` (Antigravity)
- `~/.claude/skills/cross-ai-review` (Claude Code)
- `~/.codex/skills/cross-ai-review` (Codex)

For safety, `install.sh` never overwrites an existing real directory or a symlink pointing elsewhere. Remove conflicts manually before retrying, or uninstall links created by this repo with `./install.sh --uninstall`.

## CLI Usage Examples

```bash
REVIEW_PY=~/cross-ai-review/skills/cross-ai-review/scripts/review.py

# 1. Auto-route from Antigravity to Codex (requires verified_backends.json attestation)
python3 "$REVIEW_PY" --host agy --cwd "$PWD" --mode plan --input-file /tmp/proposal.md

# 2. Explicit Codex review with DeepSeek profile
python3 "$REVIEW_PY" --host agy --reviewer codex --profile deepseek --cwd "$PWD" < /tmp/proposal.md

# 3. Parallel multi-reviewer audit
python3 "$REVIEW_PY" --host agy --reviewer codex,claude --cwd "$PWD" --mode plan --json < /tmp/proposal.md

# 4. Code change review (collects hardened git status + diff automatically)
python3 "$REVIEW_PY" --host agy --reviewer codex --mode code --cwd "$PWD" < /tmp/change-notes.md

# 5. Explicit Agy review (short prompts <= 102,400 UTF-8 bytes; --effort requires --model;
# headless agy denies shell `run_command` via --settings, so include explicit relative file paths)
python3 "$REVIEW_PY" --host codex --reviewer agy --cwd "$PWD" --model gemini-4-neon-high --effort medium < /tmp/proposal.md

# 6. Follow-up / re-review in the same archived session
python3 "$REVIEW_PY" --host agy --cwd "$PWD" --resume latest < /tmp/followup.md
python3 "$REVIEW_PY" --host agy --cwd "$PWD" --resume 20261223-120000-a1b2c3 --reviewer all < /tmp/followup.md

# 7. Archive inspection and retention cleanup
python3 "$REVIEW_PY" --list
python3 "$REVIEW_PY" --show latest
python3 "$REVIEW_PY" --prune --keep-days 30
```

## Claude Isolation & IP-Guard Hooks

By default, `ClaudeAdapter` invokes `claude -p --setting-sources user --strict-mcp-config ...`, which ignores repository/local `.claude/settings.json` hooks and all MCP servers while preserving your user-level `~/.claude/settings.json` defaults and user IP-Guard hooks (`~/.claude/scripts/`). Pass `--isolated` to switch to `--restricted --strict-mcp-config` (skips user settings and IP-Guard hooks, confining file tools strictly to `--cwd`).

Note: `claude auth status` must report logged-in credentials before live Claude reviews succeed (run `claude auth login` if needed).

## Repository Trust Boundary

Although `review.py` neutralizes Git external diff/filter drivers and isolates project Claude hooks/MCPs, `cross-ai-review` is intended for **user-trusted local workspaces**. Review untrusted third-party repositories inside an OS/container sandbox.

## Verification

```bash
# Offline unit & local integration suite
python3 -m unittest discover -s ~/cross-ai-review/tests -p 'test_*.py' -v

# Live read-only smoke tests (writes version-bound attestations to ~/.cache/cross-ai-review/verified_backends.json)
python3 ~/cross-ai-review/tests/smoke_test.py --backends codex,agy
```

## Future MCP Extension

Because `scripts/review.py` is standalone and decoupled from `SKILL.md`, a thin stdio MCP wrapper can call `review.py` (or import its helpers) later if you ever need explicit MCP tool exposure in non-Skill clients.
