# cross-ai-review

An independent, read-only cross-agent review tool that dispatches technical plans, code changes, and proposals from one coding agent to another without touching the target repository.

## Language

**Host**:
The coding agent environment that initiates a **Review Run** (`agy`, `claude`, `codex`, or `unknown`).
_Avoid_: caller, runtime

**Reviewer**:
An independent target agent (`codex`, `claude`, or `agy`) invoked in read-only mode to critique a proposal or diff.
_Avoid_: backend, provider, agent

**Review Run**:
A single review invocation together with its immutable input, per-**Reviewer** findings, and metadata record, identified by a unique `run_id`.
_Avoid_: job, execution, task

**Review Session**:
An external **Reviewer** conversation continued across an initial **Review Run** and subsequent `--resume` follow-up **Review Run**s, identified by a `session_id`.
_Avoid_: thread, conversation

**Review Archive**:
A local persistence directory outside the target repository that stores **Review Run** records, coordinates concurrent locks, and retains **Attestation** records.
_Avoid_: cache, store

**Attestation**:
A record binding a **Reviewer**'s passed live read-only smoke check to a specific CLI version, used to gate automatic **Reviewer** routing.
_Avoid_: verification, certification

**Repo Verification**:
The two-state determination (`observed_tool_read` or `unverified`) of whether telemetry showed a **Reviewer** reading files in the target repository.
_Avoid_: grounding, tool check

**Workspace Hygiene**:
The invariant that a **Review Run** never writes proposals, archives, or temporary artifacts inside the target repository.
_Avoid_: isolation

**Isolated Mode**:
A Claude **Reviewer** mode that skips user-level settings and hooks and restricts file tools strictly to the target working directory.
_Avoid_: sandbox
