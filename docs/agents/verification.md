# Verification & Code-Review Guide

## Automated Checks

Run the full check suite (shell syntax, `mypy --python-version 3.11` and `ruff --select F,B` across `skills/cross-ai-review/scripts/review.py` and `tests/`, `O_DIRECTORY` symlink-classification AST guardrail, and buffered timeout-guarded offline `unittest` suite `tests/test_*.py` with host Reviewer CLI sentinels on `PATH`) via:

```bash
./scripts/check.sh
```

During TDD red/green slices, run static checks or a single test class/method (30s timeout guard):

```bash
./scripts/check.sh --lint
./scripts/check.sh --test tests.test_review.ReadOnlyArchiveTests
```

New offline tests may be added as separate seam-scoped `tests/test_*.py` modules rather than growing `tests/test_review.py` indefinitely. Always guard test runs with `timeout` (handled automatically by `./scripts/check.sh`) so pipe or lock regressions fail fast instead of hanging.

## Two-Axis `/code-review` Commands

This machine runs Git 2.25.1, which does not support `git diff --merge-base`. Use these commands when preparing `/code-review`:

```bash
git diff "$(git merge-base <fixed-point> HEAD)" HEAD
git ls-files --others --exclude-standard
git log <fixed-point>..HEAD --oneline
```

Include `CODING_STANDARDS.md` (alongside `AGENTS.md`, `GLOSSARY.md`, `docs/adr/`, and `docs/agents/domain.md`) as a Standards source.

## Push & Issue Closure Gate

After TDD, local commits, `/code-review` fixes, and `./scripts/check.sh` pass, report the commits, verification output, and review findings to the user first. Wait for explicit user confirmation before pushing `origin/main` or commenting/closing issues via `docs/agents/issue-tracker.md`.
