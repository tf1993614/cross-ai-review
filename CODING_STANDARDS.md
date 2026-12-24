# Coding Standards

Judgement calls and domain invariants for `/code-review` (mechanical checks live in `./scripts/check.sh`).

## Architecture & Domain Alignment

- Keep `skills/cross-ai-review/scripts/review.py` as a single stdlib-only Python 3.11+ executable (`docs/adr/0001-single-file-review-script.md`), organized in cohesive internal sections.
- Preserve `<reviewer>-<sha16>.lock` naming, persistent lock files (never auto-unlink), single `.lock` ownership per top-level operation (no nested `.lock` opens), and `meta.json` as authoritative over derived `index.jsonl` and `latest` (`docs/adr/0002-archive-locking-and-authoritative-meta.md`).
- Use canonical terms from `GLOSSARY.md` (`Host`, `Reviewer`, `Review Run`, `Review Session`, `Review Archive`, `Attestation`, `Repo Verification`, `Workspace Hygiene`, `Isolated Mode`).
- Check parent spec (`#1`) and sibling ticket scope before flagging phased public interfaces (whose follow-up callers land in subsequent tickets) as speculative generality.

## POSIX & Persistence Invariants

- Split JSONL strictly on `"\n"` (`raw.split("\n")`) rather than `.splitlines()` so unescaped `\u2028`/`\u2029`/`\x85` inside JSON strings stay intact.
- When opening directories with `O_DIRECTORY | O_NOFOLLOW` on Linux, classify symlinks explicitly on `ENOTDIR` via `os.lstat` (`S_ISLNK`).
- When opening regular files read-only (`O_RDONLY | O_NOFOLLOW | O_NONBLOCK`), verify `stat.S_ISREG(os.fstat(fd).st_mode)` immediately to reject directories, FIFOs, and sockets cleanly.
- On Git 2.25.1, `git rev-parse --show-toplevel` silently returns `not a git repository` when `.git`, `.git/HEAD`, `.git/objects`, or `.git/refs` is unreadable/unsearchable or a broken symlink; classify genuine non-Git directories only after confirming no ancestor `.git` entry is inaccessible or broken.
- Keep JSON and Markdown report renderers strictly memory-backed (`ArchivedRun`) without reopening response files from disk, and use `.get(...)` defaults on optional display fields so minimal/partial `meta.json` or `index.jsonl` entries render without `KeyError`.

## Offline Test Standards (`tests/test_review.py`)

- Target agreed public seams using local-substitutable dependencies (real temp dirs, real cross-process `fcntl.flock`, real local `git` repos, and fake CLI scripts on `PATH`).
- Synchronize cross-process lock and concurrency tests with readiness pipes or barriers rather than `sleep`.
- Terminate/reap child processes before reading stderr/stdout on failure; read child pipes only after verifying failure, never as an eagerly evaluated argument to `assert*(..., msg)` while the child waits on `stdin`.
- Assert a diagnostic substring from the expected failure path when testing fake-CLI or Git errors (never bare `assertRaises(ReviewError)` alone) so broken shims (e.g. `exit 127` on narrowed `PATH`) cannot pass falsely.
