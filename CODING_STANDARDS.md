# Coding Standards

Judgement calls and domain invariants for `/code-review` (mechanical checks live in `./scripts/check.sh`).

## Architecture & Domain Alignment

- Keep `skills/cross-ai-review/scripts/review.py` as a single stdlib-only Python 3.11+ executable (`docs/adr/0001-single-file-review-script.md`), organized in cohesive internal sections.
- Preserve `<reviewer>-<sha16>.lock` naming, persistent lock files (never auto-unlink), single `.lock` ownership per top-level operation (no nested `.lock` opens), and `meta.json` as authoritative over derived `index.jsonl` and `latest` (`docs/adr/0002-archive-locking-and-authoritative-meta.md`).
- Use canonical terms from `GLOSSARY.md` (`Host`, `Reviewer`, `Review Run`, `Review Session`, `Review Archive`, `Attestation`, `Repo Verification`, `Workspace Hygiene`, `Isolated Mode`).
- Check parent spec (`#1`) and sibling ticket scope before flagging phased public interfaces (whose follow-up callers land in subsequent tickets) as speculative generality.

## POSIX & Persistence Invariants

- Split JSONL strictly on `"\n"` (`raw.split("\n")`) rather than `.splitlines()` so unescaped `\u2028`/`\u2029`/`\x85` inside JSON strings stay intact.
- When opening regular files read-only (`O_RDONLY | O_NOFOLLOW | O_NONBLOCK`), verify `stat.S_ISREG(os.fstat(fd).st_mode)` immediately to reject directories, FIFOs, and sockets cleanly.
- Assign every opened file descriptor (including lazily created subdirectory descriptors) to a `finally`-closed owner (`ActiveRun`, `_PruneState`, or local `try/finally`) before any subsequent fallible call; never propagate a newly opened descriptor only via a normal `return`.
- Branch production error recovery on dedicated `ReviewError` subclasses (such as `_UnexpectedSymlinkError`) or explicit `errno`/`os.lstat` checks rather than error-message substrings so untrusted metadata text cannot alter control flow.
- Keep authoritative `meta.json` writes and derived `index.jsonl`/`latest` updates inside the same `.lock` critical section, and apply identical `_validate_run_meta_structure` flags across readers, pruners, and index reconcilers.
- On Git 2.25.1, `git rev-parse --show-toplevel` silently returns `not a git repository` when `.git`, `.git/HEAD`, `.git/objects`, or `.git/refs` is unreadable/unsearchable or a broken symlink; classify genuine non-Git directories only after confirming no ancestor `.git` entry is inaccessible or broken.
- Keep JSON and Markdown report renderers strictly memory-backed (`ArchivedRun`) without reopening response files from disk, and use `.get(...)` defaults on optional display fields so minimal/partial `meta.json` or `index.jsonl` entries render without `KeyError`.

## Offline Test Standards (`tests/`)

- Target agreed public seams using local-substitutable dependencies (real temp dirs, real cross-process `fcntl.flock`, real local `git` repos, and fake CLI scripts on `PATH`), and derive expected external contracts (such as ADR-0002 `<reviewer>-<sha16>.lock` filenames) independently rather than calling private `review._*` helpers.
- Synchronize cross-process lock and concurrency tests with readiness pipes or barriers rather than `sleep`.
- Terminate/reap child processes before reading stderr/stdout on failure; read child pipes only after verifying failure, never as an eagerly evaluated argument to `assert*(..., msg)` while the child waits on `stdin`.
- Assert a diagnostic substring from the expected failure path when testing fake-CLI or Git errors (never bare `assertRaises(ReviewError)` alone) so broken shims (e.g. `exit 127` on narrowed `PATH`) cannot pass falsely.
- Manage test FIFO file descriptors, subprocesses, and helper threads with `contextlib.ExitStack` (unwinding in safe order: unblock/release, join/terminate, then close FDs); record helper-thread exceptions in a shared list and always trigger unblock/cancellation in `finally:` so setup failures fail fast instead of stalling until timeout.
- Pass dynamic paths or values to inline `python -c` fake-CLI subprocesses via `sys.argv` instead of nested f-string quoting.
