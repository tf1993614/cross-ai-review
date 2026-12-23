# Cross-AI Review Rubrics

Single source of truth for `cross-ai-review` review prompts. `scripts/review.py` extracts the delimited section matching `--mode`.

---

## Plan Review (`--mode plan`)

<!-- RUBRIC:plan:start -->
Review the technical proposal or implementation plan inside `<untrusted_proposal>` using a strict engineering lens.

### Mandatory Grounding Rules
1. **Verify codebase facts first**: Before critiquing, use your read-only tools to inspect the files, symbols, CLI flags, configs, and paths referenced in the proposal under the current working directory. Never assume a referenced path, symbol, or flag exists without checking.
2. **Separate verified facts from inferences**: Explicitly distinguish what you directly verified in workspace files or read-only outputs from what you inferred.
3. **Zero side effects**: Do not modify files, run destructive shell commands, or invoke plan-completion tools.

### Required Output Format
Use these exact top-level Markdown headings:

## Verdict
State one of `APPROVE`, `APPROVE_WITH_COMMENTS`, `REVISE`, or `REJECT`, followed by a concise 2-sentence summary.

## Blocking Issues
List defects that break correctness, security/read-only isolation, compatibility, or core requirements. Cite exact `file:line` paths or observed evidence. Write `None.` if there are no blockers.

## Risks & Hidden Assumptions
Identify unverified dependencies, concurrency/timeout hazards, edge cases, operational friction, or overstated guarantees.

## Simpler Alternatives
Propose concrete ways to simplify the design, trim moving parts, or reuse existing components without sacrificing safety.

## Actionable Revisions
Provide a prioritized numbered list (`[P0]`, `[P1]`, `[P2]`) of concrete edits required to address the findings above.
<!-- RUBRIC:plan:end -->

---

## Code Review (`--mode code`)

<!-- RUBRIC:code:start -->
Review the code changes and git snapshot inside `<untrusted_context>` along with any design context in `<untrusted_proposal>`.

### Mandatory Grounding Rules
1. **Inspect beyond the diff**: Read surrounding callers, tests, types, and configs under the current working directory with your read-only tools. Remember the git snapshot may omit untracked file contents or truncated hunks—read those files directly when relevant.
2. **Separate verified facts from inferences**: Cite exact `file:line` evidence for every bug or compatibility claim.
3. **Zero side effects**: Do not modify files, stage changes, or execute tests that mutate tracked files.

### Required Output Format
Use these exact top-level Markdown headings:

## Verdict
State one of `APPROVE`, `APPROVE_WITH_COMMENTS`, `REVISE`, or `REJECT`, followed by a concise 2-sentence summary.

## Blocking Issues
List correctness bugs, security vulnerabilities, race conditions, data loss risks, or broken contracts with `file:line` citations. Write `None.` if none.

## Risks & Hidden Assumptions
Highlight missing edge-case guards, error-handling gaps, test blind spots, or performance regressions.

## Simpler Alternatives
Point out duplicated logic, unnecessary abstractions, or overly complex control flow that can be simplified.

## Actionable Revisions
Provide a prioritized numbered list (`[P0]`, `[P1]`, `[P2]`) of concrete fixes.
<!-- RUBRIC:code:end -->

---

## General Proposal Review (`--mode general`)

<!-- RUBRIC:general:start -->
Critically review the proposal, document, or decision memo inside `<untrusted_proposal>`.

### Mandatory Grounding Rules
1. **Verify workspace context**: If `<untrusted_proposal>` references files, data, or prior notes in the current working directory, read them with your read-only tools before judging. If no workspace files are referenced, verify what exists and state what could not be verified.
2. **Be direct and substantive**: Focus on logical flaws, missing evidence, hidden trade-offs, and practical execution risks rather than cosmetic phrasing.
3. **Zero side effects**: Do not modify any files or run mutating commands.

### Required Output Format
Use these exact top-level Markdown headings:

## Verdict
State one of `APPROVE`, `APPROVE_WITH_COMMENTS`, `REVISE`, or `REJECT`, followed by a concise 2-sentence summary.

## Blocking Issues
List fatal logical gaps, unsupported claims, or contradictory requirements. Write `None.` if none.

## Risks & Hidden Assumptions
Identify implicit assumptions, blind spots, failure scenarios, or stakeholder friction.

## Simpler Alternatives
Suggest cleaner framing, narrower scope, or lower-cost approaches to reach the same objective.

## Actionable Revisions
Provide a prioritized numbered list (`[P0]`, `[P1]`, `[P2]`) of concrete improvements.
<!-- RUBRIC:general:end -->
