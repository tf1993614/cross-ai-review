# cross-ai-review

## Agent skills

### Issue tracker

Issues and specs are tracked in GitHub Issues via the `gh` CLI. See `docs/agents/issue-tracker.md`.

### Triage labels

Five canonical triage roles mapped 1:1 (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

Single-context layout (`GLOSSARY.md` and `docs/adr/` at the repo root, created lazily). See `docs/agents/domain.md`.

### Verification & code-review

Run `./scripts/check.sh` for timeout-guarded offline tests, `mypy`, `ruff`, and shell checks. Before `/code-review`, pushing, or closing issues, see `docs/agents/verification.md`.
