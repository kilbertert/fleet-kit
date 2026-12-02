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

## 2. Choose authors by deliverable, verification by risk

Before assigning work, the coordinator inspects the requirement, callers, tests and candidate paths. Ask of each proposed slice: what can it deliver and how can someone accept it without an unfinished sibling? Keep an implementation, its unit tests and the usage notes for the same outcome together. Two folders, layers or agents are not two deliverables. If work shares a state machine or needs another slice to function, keep one author unless a compatible prerequisite is first landed.

Use the existing classifier with the task plan on stdin. Set both booleans from evidence: `high_risk` includes external API, authentication and runtime/security boundaries; `kernel_contract` means a downstream kernel contract changes. Resolve uncertainty before dispatch (retain independent verification when risk is uncertain). The coordinator fills in the plan, not the user:

```sh
fleet-domain-topology --classify --paths 'src/feature/summary.py,docs/summary.md' --plan-json - --json <<'PLAN'
{"high_risk":false,"kernel_contract":false,"slices":[]}
PLAN
```

When any candidate filename contains a comma, pass every candidate with a separate `--path` instead of CSV. Use an empty list for a single combined outcome. For multiple independent outcomes, list each as `{"outcome":"...","acceptance":"...","paths":["..."]}` with exact candidate files. Read the three decisions separately:

- `dispatch_mode=single-session`: one author, one worktree. `four-wave`: assign only the accepted, disjoint slices; `coordinator_paths` stay out of worker scopes.
- `contract_first=true`: establish and independently verify the compatible contract before dependent implementation, even if there is only one author. Keep kernel contract files out of worker scopes. After the contract lands, replan on the new base without its frozen files before launching workers.
- `v1_required=true`: obtain fresh-context verification before merge regardless of author count. Earlier path-based obligations still apply.

A bare `--classify` is a compatible **path hint** for CI, not a live assignment. On unsupported flags, invalid input or unknown ownership, do not launch writers from a path hint. Update the CLI or resolve the plan and reclassify. Replan when candidate paths or dependencies change.

## 3. Execute the four waves

1. **Wave 0 — Freeze `kernel` Design Rules (serial)**:
   - If `contract_first` is true, land the compatible kernel change before its consumers; otherwise reserve the necessary scopes without creating an empty kernel PR.
   - If multiple parallel PRs will add ADRs, reserve distinct ADR numbers up front and defer shared index edits (`serial_paths`) until final rebase.
   - **Completion criterion**: required contracts are available and write scopes are fixed.
2. **Wave 1 — Parallel Disjoint Worktrees (`stream` / `platform`)**:
   - Start one isolated Git worktree per independently acceptable slice. Give each worker its literal file list and allowed domains; a shared domain is not a shared write scope.
   - Include the domain's co-located unit tests inside the same worker's task (never outsource unit tests to a separate QA worker).
   - Forbid edits to `serial_paths` (such as `VERSION`, release notes, or shared lockfiles) inside parallel feature branches.
   - In the worker's actual worktree root (also at coordinator acceptance), run:
     ```bash
     fleet-domain-topology --repo . --enforce --base origin/main --allow <DOMAINS> --allow-path <FILE>  # repeat --allow-path for each file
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
2. **Event-first review on the current PR head**:
   - At Ready, read the current review and check states. On a review notification, triage it immediately; on a required check failure, inspect the failed job immediately. Re-read the head before acting on a delayed or duplicate event. If notifications are unavailable or missed, reconcile both states with a bounded status check; never delay an available result for a timer.
   - Combine confirmed fixes and a required base update in one checked push. With no change to make, do not push to restart CI. Merge only after review disposition and required deterministic checks on the current candidate.
3. **Horizontal sharding over coverage cuts**:
   - Never drop cross-domain suites on the final merge gate merely because `domain_topology` isolates write scopes (write-scope domains are not guaranteed to be acyclic runtime import graphs). Use `.fleet-kit.json` `ci_gate` (`actions/ci-{plan,shard,verify}@v1`) for three-dot merge-base tiering + LPT horizontal sharding while preserving 100% aggregated pass/skip floors.
