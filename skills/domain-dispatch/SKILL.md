---
name: domain-dispatch
description: >-
  Route coding tasks between single-session delivery and four-wave multi-agent parallel worktrees
  using fleet-kit's orthogonal domain_topology contract. Use when partitioning a repository into
  disjoint ownership domains, planning a cross-domain feature or /swarm refactor, locking parallel
  worker writeScope with fleet-domain-topology --enforce, or dispatching a context-isolated IV&V
  verifier agent.
---

# Orthogonal Domain Dispatch

Use this procedure **silently and autonomously** on any coding, refactoring, or release task in a repository with `domain_topology`. Keep routing invisible to the user: never ask the user to classify single-session vs four-wave, name domain IDs, run CLI commands, or manually invoke `/swarm`.

## 1. Inspect the repository topology (silent)

1. Check `.fleet-kit.json` for `domain_topology` (if already injected by `SessionStart` hook, skip redundant reads).
   - If present, locate the candidate target files for the user's request.
   - If absent and the user explicitly asks to onboard the repository, design four orthogonal roles (`kernel`, `stream`, `platform`, `verifier`) plus `serial_paths` following the dispatch guide (`docs/domain-dispatch.md` upstream, `docs/DOMAIN-DISPATCH.md` in the mirror), add `domain_topology` to `.fleet-kit.json`, and verify `fleet-domain-topology --self-check` reports `0` orphans and `0` overlaps.
2. **Completion criterion**: every candidate file path maps to a declared domain (`unmapped` is empty); if any new path is unmapped under `require_full_coverage: true`, assign its owner in `.fleet-kit.json` and confirm `fleet-domain-topology --self-check` exits `0`.

## 2. Silently classify single-session vs four-wave dispatch

Run `fleet-domain-topology --classify --paths "<csv>" --json` (or `--base origin/main --json` on an existing branch) without asking the user:

- **Single-session (`dispatch_mode = single-session`)**:
  - Changes stay within one non-verifier domain and do not alter downstream `kernel` contracts.
  - Execute directly in one session and one task branch, shipping code and co-located unit tests together. Do **not** split into parallel worktrees.
  - Before final merge on external API, auth, or runtime-contract changes, silently run Step 4 (context-isolated verifier subagent).
- **Four-wave (`dispatch_mode = four-wave`)**:
  - Changes span two or more non-verifier domains, or alter a `kernel` contract consumed by downstream `stream`/`platform` domains.
  - Autonomously orchestrate Step 3 behind the scenes using native worktree and subagent delegation tools (do **not** wait for the user to invoke `/swarm`; if `/swarm` is already active, coordinate through it).

## 3. Execute the four waves

1. **Wave 0 — Freeze `kernel` Design Rules (serial)**:
   - Land shared interfaces, schemas, or security invariants (`kernel` domains) in a focused PR first and merge to the default branch.
   - If multiple parallel PRs will add ADRs, reserve distinct ADR numbers up front and defer shared index edits (`serial_paths`) until final rebase.
   - **Completion criterion**: `kernel` PR merged and local default branch fast-forwarded.
2. **Wave 1 — Parallel Disjoint Worktrees (`stream` / `platform`)**:
   - Start one isolated Git worktree per disjoint domain.
   - Include the domain's co-located unit tests inside the same worker's task (never outsource unit tests to a separate QA worker).
   - Forbid edits to `serial_paths` (such as `VERSION`, release notes, or shared lockfiles) inside parallel feature branches.
   - Before committing or accepting any worker's output, run:
     ```bash
     fleet-domain-topology --enforce --base origin/main --allow <DOMAIN_ID>
     ```
   - **Completion criterion**: `--enforce` exits `0` and the domain's declared `verify` commands pass for every worker.
3. **Wave 2 — Context-Isolated IV&V Verification (`verifier`)**:
   - Proceed to Step 4 using a fresh verifier context.
4. **Wave 3 — Serial Integration & Release (`platform` + `verifier`)**:
   - Merge PRs bottom-up (`kernel -> stream -> platform`) after required deterministic CI passes.
   - Run version bumps and release metadata updates serially in a dedicated release-prep PR (`fleet-domain-topology --enforce --base origin/main --allow <PLATFORM> --allow-serial`).
   - Retire completed worktrees and archive ephemeral task sessions; keep durable architectural knowledge in repository docs, ADRs, and persistent memory rather than long-lived module chat threads.

## 4. Dispatch a context-isolated IV&V verifier

Never ask the authoring session to rubber-stamp its own high-risk diff using shared conversation history:

1. Launch a fresh subagent or independent reviewer session with **only**:
   - The git diff (`git diff origin/main...HEAD`) or PR reference;
   - The explicit acceptance contract, security invariants, and black-box verification commands;
   - Zero author chain-of-thought or justification prose.
2. Require concrete command exit codes, black-box harness checks (running the real service on a throwaway data root when available), negative/unauthorized boundary probes, and rollback symmetry checks.
3. Cap generator-verifier fix loops at **2 rounds**; if a failure persists after 2 rounds, stop and escalate for architectural re-planning.
4. **Completion criterion**: verifier reports concrete observed pass/fail evidence with exact scopes and unverified gaps explicitly stated.

## 5. Pre-Push Fast Gate & Preemptive Review Protocol

Minimize serial PR merge latency without weakening deterministic CI or Rulesets:

1. **Pre-push local fast gate (<15s) before opening a Ready PR**:
   - Run repository formatter/linter, policy/topology checks (`fleet-domain-topology --enforce` / `policy-gate`), and targeted single-worker tests for touched modules (`-n 0` where supported to avoid host-wide multi-worker slot contention).
   - For high-risk changes requiring Step 4 (`V1` context-isolated verifier), complete `V1` verification *before* marking the PR Ready so obvious defects never burn a remote CI round.
2. **2.5-minute preemptive review & main-sync coalescing**:
   - Once a PR is Ready, do **not** block blindly on `gh pr checks --watch` until the full CI run completes before inspecting advisory review feedback (`Devin Review`).
   - Check advisory review arrival around `T ≈ 2–2.5 min` concurrently with CI; if actionable findings exist or `origin/main` has advanced, coalesce the fix + `origin/main` sync into **one** push so `concurrency.cancel-in-progress: true` preempts the in-flight run instead of running 2–4 back-to-back CI cycles.
3. **Horizontal sharding over coverage cuts**:
   - Never drop cross-domain suites on the final merge gate merely because `domain_topology` isolates write scopes (write-scope domains are not guaranteed to be acyclic runtime import graphs). Use `.fleet-kit.json` `ci_gate` (`actions/ci-{plan,shard,verify}@v1`) for three-dot merge-base tiering + LPT horizontal sharding while preserving 100% aggregated pass/skip floors.
