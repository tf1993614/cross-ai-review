---
name: cross-ai-review
description: >-
  Run a cross-AI read-only review of a plan, code change, or proposal via another
  agent CLI (Codex, Claude Code, or Antigravity). Use ONLY when the user explicitly
  asks another AI, Codex, GPT, Claude, Gemini, or Antigravity to review, audit,
  or critique a proposal, plan, or diff, or asks to follow up on a prior review.
---

<!--
Invocation note: Keeping `description` makes this skill discoverable from natural-language
explicit requests (e.g., "让 Codex 审一下这个方案"), at the cost of a small always-loaded
description pointer and without a mechanical zero-false-trigger guarantee. If you want
strictly manual `/cross-ai-review` invocation with zero background context load, add
`disable-model-invocation: true` to the frontmatter above.
-->

# Cross-AI Review

Send the current plan, code change, or proposal to an independent read-only reviewer CLI via `./scripts/review.py`, archive the run in `~/.cache/cross-ai-review/`, and report the critique faithfully with your point-by-point response.

Rubric definitions live in [review-rubrics.md](./references/review-rubrics.md). CLI flags and `--resume` options live in `./scripts/review.py --help`.

## Steps

### 1. Select Invocation Parameters

- Always pass `--host <agy|claude|codex>` matching your own runtime so host env conflicts never block or misroute the review.
- Always pass `--cwd "$PWD"` pointing at the target workspace root.
- Choose `--mode`: `plan` (default for proposals/architecture), `code` (for repo changes; `review.py` captures hardened `git status`/`git diff` automatically), or `general`.
- Add `--reviewer` (default `auto`: `agy->codex`, `claude->codex`, `codex->claude`; `agy` is explicit-only via `--reviewer agy`), `--profile` (Codex only, e.g., `deepseek`), `--model`, `--effort`, or `--focus` only when requested or appropriate.
- When continuing an existing review, use `--resume <run_id|latest>` (with `--reviewer <name|all>` for multi-reviewer parents). Never modify files inside the target repository to pass proposals.

### 2. Pass the Proposal Without Touching the Repository

Make the input self-contained: include the full proposal, explicit constraints/assumptions, exact referenced file paths, and any specific open questions. (When targeting `--reviewer agy`, always list explicit relative file paths because headless `agy` denies shell commands like `run_command` and relies on `read_file`.)

Prefer a temporary file outside the workspace (removed after the run) to eliminate heredoc delimiter collisions:

```bash
REQ_FILE=$(mktemp /tmp/cross-ai-review-req.XXXXXX.md)
trap 'rm -f "$REQ_FILE"' EXIT
# Write the full proposal into "$REQ_FILE", then run:
python3 ./scripts/review.py \
  --host <agy|claude|codex> \
  --cwd "$PWD" \
  --mode plan \
  --input-file "$REQ_FILE" \
  --json
```

If piping via `stdin` heredoc instead, verify your sentinel token does not appear anywhere in the proposal text first. Run `./scripts/review.py` relative to this `SKILL.md` directory and wait patiently (default `--timeout` is `600` seconds for deep reasoning).

### 3. Validate Output Status and Evidence Before Reporting

Inspect the JSON or structured output from `review.py` for every reviewer:

- Check `execution_ok`, `review_valid` (`valid` | `suspect` | `invalid`), `repo_verification` (`observed_tool_read` | `unverified`), `resumable`, and `validity_warnings`.
- **Never claim the reviewer verified repository facts** when `repo_verification` is `unverified`; explicitly state whether read-tool execution was observed in CLI telemetry or remains unverified.
- If a reviewer failed (`status: "error"`) or returned an auth/permission block, report the exact failure and `stderr` path rather than guessing or substituting another reviewer silently.

### 4. Synthesize Faithfully and Take Point-by-Point Stances

Present your report to the user in two clearly separated parts:

1. **Reviewer Findings (Unfiltered)**: Quote or faithfully summarize each reviewer's `Verdict`, `Blocking Issues`, `Risks & Hidden Assumptions`, and `Simpler Alternatives` without softening or omitting objections. State `run_id`, `session_id` (if `resumable`), and `repo_verification` status.
2. **Your Point-by-Point Response**: Address each substantive point explicitly with one of:
   - **Adopt**: Concrete revision you propose.
   - **Partially Adopt**: What you accept vs. what stays unchanged, with reasoning.
   - **Push Back**: Direct rebuttal citing verified files, configs, or command outputs you checked yourself.

Wait for the user's decision before editing code or running a `--resume` follow-up round.
