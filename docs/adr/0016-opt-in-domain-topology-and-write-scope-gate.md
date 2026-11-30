---
status: accepted
---

# Opt-in Orthogonal Domain Topology and Write-Scope Gate

## Context

When multiple coding agents or developers refactor or deliver features concurrently in separate Git worktrees on the same repository, non-orthogonal partitions (mixing business streams, third-party vendor adapters, and release activities as peer buckets) and shared single-writer index files (`VERSION`, changelog/release notes, ADR indexes) produce severe write-set collisions, rebase churn, and duplicated architectural work.

At the same time, copying a bespoke domain-checking script into every repository would reintroduce template drift — the exact failure mode retired by [ADR 0015](0015-fleet-kit-zero-copy-deterministic-governance.md).

## Decision

1. Extend the optional `.fleet-kit.json` contract (`fleet.config/v1`, backward compatible) with an opt-in `domain_topology` object declaring:
   - `domains`: orthogonal ownership domains (`role` in `kernel | stream | platform | verifier`), each with `summary`, `globs`, optional `exclude`, and optional default `verify` commands;
   - `kernel_domains` & `verifier_domains` (defaulting from `role`);
   - `serial_paths`: single-writer or index hotspot files that parallel feature workers must not touch concurrently;
   - `require_full_coverage` (default `true`): asserts every tracked file in `git ls-files` belongs to **exactly one** domain (`0` unmapped orphans, `0` multi-domain overlaps).
2. Add `packages/policy-gate/domain-topology.mjs` (zero-dependency Node 22 ESM CLI) with four deterministic modes:
   - `--self-check`: schema validation + full-tree disjoint coverage assertion (fail-closed);
   - `--summary`: renders a Markdown ownership table directly from `.fleet-kit.json`;
   - `--classify`: maps changed paths to touched domains, kernel contract impact, serial hotspots, and recommended dispatch mode (`single-session` vs `four-wave`) — purely informational (exit `0`);
   - `--enforce --allow <domains> [--allow-serial]`: fail-closed write-scope guard for parallel multi-agent worktrees before commit/accept.
3. Integrate `domain-topology.mjs` into `packages/policy-gate/policy-gate.mjs` (`actions/policy-gate@v1`):
   - When `domain_topology` is absent, skip cleanly (exit `0`) for full backward compatibility.
   - When `domain_topology` is present, run `--self-check` (fail-closed) and, on PR diffs (`--base`), run `--classify --committed-only` as an informational routing report.
4. Publish repo-agnostic guidance (`docs/DOMAIN-DISPATCH.md`), a reusable agent skill (`skills/domain-dispatch/SKILL.md`), and a fail-open `SessionStart` hook adapter (`packages/policy-gate/domain-topology-hook.mjs` supporting `agy`, `claude`, and `codex`) so agents silently classify requests and orchestrate single-session vs four-wave delivery (`Kernel Contract -> Parallel Disjoint Worktrees -> Context-Isolated IV&V Verifier -> Serial Release`) without manual user commands.

## Alternatives Considered

- **Copy a per-repository Python domain checker into each consumer's `tools/` directory**: Strongest case is complete per-repo customizability without waiting on a shared tool release. Rejected because copying deterministic governance scripts into every consumer repo recreates template drift across the fleet and violates the zero-copy thin-shell contract established in ADR 0015.
- **Make `--enforce` a mandatory blocking GitHub CI gate limiting every PR to one domain**: Strongest case is mechanically preventing all cross-domain edits in CI. Rejected because small, legitimate two-domain fixes and coordinated kernel-plus-adapter PRs would constantly need waivers, causing engineers to weaken or ignore the gate. Keeping `--self-check` blocking in CI while making `--enforce` an explicit worker-level write-scope lock preserves both strict parallel safety and low-friction single-PR delivery.
- **Build a stateful multi-agent workflow orchestrator daemon inside `fleet-kit`**: Strongest case is centralized task state and automated wave transitions. Rejected because `fleet-kit` is strictly a 100% deterministic Layer 2 governance suite (ADR 0015); orchestration belongs to interactive agent harnesses and native Git worktree workflows.

## Consequences

- **Easier**: Any repository in the fleet can adopt orthogonal domain ownership, orphan-free coverage enforcement, and parallel worker write-scope locking by adding one declarative `domain_topology` block to `.fleet-kit.json` with zero copied scripts.
- **Harder / Capped**: Repositories that enable `require_full_coverage: true` must map every new top-level file or directory to an owning domain in `.fleet-kit.json` within the same PR; `--self-check` fails closed until ownership is assigned.
