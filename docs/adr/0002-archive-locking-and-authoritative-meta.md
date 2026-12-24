# Preserve lock naming, never unlink flock files, and treat meta.json as authoritative

The **Review Archive** preserves `<reviewer>-<sha16>.lock` for **Review Session** locks alongside `run-<run_id>.lock` for active **Review Run** locks, keeps lock files persistent without automatic `unlink()`, enforces a single `.lock` owner per top-level operation, and defines `meta.json` as authoritative state with `index.jsonl` and `latest` as derived state.

## Considered Options

- **Prefix session locks (`session-<reviewer>-<sha16>.lock`)**: breaks mixed-version concurrency because older processes would lock a different path for the same **Review Session**.
- **Unlink lock files after unlock or during `--prune`**: introduces classic POSIX `flock(2)` inode-replacement races where a concurrent process locks an unlinked inode while another locks a newly created file at the same path.
- **Allow nested `.lock` acquisitions across archive helpers**: Linux `flock(2)` locks bind to open file descriptions, so opening `.lock` twice within one process deadlocks itself.
- **Treat `index.jsonl` as authoritative**: three separate filesystem mutations (`meta.json`, `index.jsonl`, `latest`) cannot be crash-atomic together; keeping `meta.json` authoritative ensures derived index/symlink state stays recoverable.

## Consequences

- Lock files under `locks/` accumulate slowly across distinct **Review Run**s and **Review Session**s in v1; this is intentional and documented rather than cleaned up automatically.
- All archive operations that acquire `.lock` do so once at the top-level entry point, and all inner run/session lock attempts during `--prune` are strictly non-blocking (`LOCK_EX | LOCK_NB`), preventing lock-order deadlocks.
- Mixed-version `--prune` skips `meta.json`-less directories unless they match the generated `run_id` format and already have an unlocked `locks/run-<run_id>.lock` proving archive ownership.
- **Asymmetric old-prune caveat**: older binaries predating `locks/run-<run_id>.lock` do not inspect active run locks and fail open on `meta.json`-less directories during `--prune --keep-days 0`, so running an older `--prune` concurrently against a newer in-flight `ActiveRun` cannot protect the pre-`meta.json` window. New `ReviewArchive.prune` handles both older completed runs and new `ActiveRun` / crashed runs fail-closed.
