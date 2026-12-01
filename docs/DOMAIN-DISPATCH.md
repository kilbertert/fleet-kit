# Orthogonal Domain Topology & Four-Wave Multi-Agent Dispatch

This document defines the opt-in `domain_topology` contract in `.fleet-kit.json` and the zero-copy deterministic CLI (`packages/fleet_core/domain_topology.py`) shipped under `kilbertert/fleet-kit@v1`.

## 1. Why Orthogonal Domains + Four Waves

Splitting parallel agent sessions along mixed axes (business stream vs. vendor technology vs. release lifecycle) produces overlapping write sets, merge contention, and duplicated design work. Grounded in Parnas Information Hiding, Baldwin & Clark Design Rules (DSM), Team Topologies, and DO-178C Independent Verification & Validation (IV&V), repositories should partition ownership along **four orthogonal roles**:

| Role | Purpose | Concurrency Rule |
| :--- | :--- | :--- |
| `kernel` | Shared contracts, schemas, security invariants, core runtime (Design Rules) | Changes land **first** in small serial PRs before dependent parallel waves |
| `stream` | End-to-end user/business value slices (including co-located unit tests) | Multiple disjoint `stream` domains run **in parallel** in separate worktrees |
| `platform` | Packaging, deployment, CI/CD, environment lifecycle, release metadata | Depends one-way on `kernel`/`stream`; release version bumps run **serially** after merges |
| `verifier` | Architecture fitness tests, black-box harnesses, specs, validation receipts (IV&V) | Does **not** author module unit tests; runs in **context-isolated** verification turns |

## 2. Declarative `.fleet-kit.json` Schema (Opt-in)

Add an optional `domain_topology` block to `.fleet-kit.json`:

```json
{
  "schema": "fleet.config/v1",
  "fleet_kit_ref": "v1",
  "consensus_compatibility": ">=1.0.0 <2.0.0",
  "policy_gate": {
    "adr_check": true,
    "custom_checks": []
  },
  "domain_topology": {
    "require_full_coverage": true,
    "kernel_domains": ["L0"],
    "verifier_domains": ["V1"],
    "serial_paths": ["VERSION", "RELEASE-NOTES.md", "docs/adr-index.md"],
    "domains": {
      "L0": {
        "role": "kernel",
        "summary": "Core contracts, security boundaries, and shared runtime",
        "globs": ["src/core/**", "tests/core/**"],
        "exclude": [],
        "verify": ["pytest tests/core"]
      },
      "S1": {
        "role": "stream",
        "summary": "Primary business value stream",
        "globs": ["src/feature/**", "tests/feature/**"],
        "verify": ["pytest tests/feature"]
      },
      "P1": {
        "role": "platform",
        "summary": "Build, packaging, and deployment automation",
        "globs": ["deploy/**", ".github/**", "VERSION", "RELEASE-NOTES.md"],
        "verify": ["pytest tests/deploy"]
      },
      "V1": {
        "role": "verifier",
        "summary": "Architecture fitness guards, specs, and black-box verification",
        "globs": [".fleet-kit.json", "docs/**", "tools/verification/**"],
        "verify": ["pytest tests/architecture"]
      }
    }
  }
}
```

### CI Behavior (`actions/policy-gate@v1`)

- **Not configured**: skipped cleanly (`exit 0`).
- **Configured**:
  1. Runs `--self-check` (**fail-closed**): validates schema and asserts every tracked file in `git ls-files` matches **exactly one** domain (`0` orphans, `0` overlaps).
  2. On PR diffs (`--base`), runs `--classify --committed-only` (**informational**, `exit 0`): logs touched domains, kernel impact, serial hotspots, and recommended dispatch mode (`single-session` vs `four-wave`).

## 3. CLI Reference

Invoke via `fleet-domain-topology` or `tp-domain-topology` (when installed on `PATH`) or `python3 <fleet-kit>/packages/fleet_core/domain_topology.py`:

```bash
# Verify schema and 100% disjoint full-tree coverage
fleet-domain-topology --self-check

# Print Markdown domain table and serial hotspot list from .fleet-kit.json
fleet-domain-topology --summary

# Classify current branch + working tree changes
fleet-domain-topology --classify --base origin/main
fleet-domain-topology --classify --base origin/main --json

# Enforce strict write-scope for a parallel worker worktree before commit/accept
fleet-domain-topology --enforce --base origin/main --allow S1
fleet-domain-topology --enforce --base origin/main --allow P1 --allow-serial
```

## 4. Zero-Prompt Silent Autopilot (`SessionStart` Hook)

To make routing completely invisible to developers — so agents automatically classify plain-language requests into `single-session` vs `four-wave` without asking users to run commands or invoke `/swarm` — wire `packages/fleet_core/domain_hook.py` as a `SessionStart` hook:

```bash
# Antigravity (agy) SessionStart hook
fleet-domain-topology-hook --client agy

# Claude Code / Codex SessionStart hook
fleet-domain-topology-hook --client claude
fleet-domain-topology-hook --client codex
```

The hook reads the session payload without blocking on stdin EOF, walks up to each workspace's `.fleet-kit.json`, emits `{}` immediately once the hook payload arrives (or after a bounded 250 ms stdin deadline when no payload is sent) if `domain_topology` is absent, and injects a strictly sanitized (domain IDs, role enums, and safe paths only — no verbatim prose) silent-routing contract whenever `domain_topology` is configured.

## 5. Routing & Four-Wave Dispatch Protocol

1. **Routine single-domain task** (`dispatch_mode = single-session`, zero `kernel` contract changes):
   - Execute in **one session and one branch**, shipping code + co-located module unit tests together.
   - If the change alters external runtime contracts, auth boundaries, or high-risk flows, dispatch a **context-isolated `verifier` agent** (passing only the diff and acceptance contract, never the author's reasoning trace) before merging.
2. **Cross-domain feature or architectural refactor** (`dispatch_mode = four-wave`):
   - **Wave 0 — Contract Freeze (`kernel`)**: Land shared interface/schema changes (`kernel` domains) in a small serial PR first and reserve ADR numbers up front to prevent serial collisions.
   - **Wave 1 — Disjoint Parallel Worktrees (`stream` / `platform`)**: Launch parallel workers in isolated Git worktrees, each scoped to disjoint domains. Require `fleet-domain-topology --enforce --base origin/main --allow <DOMAIN>` to pass before commit/accept; never edit `serial_paths` (`VERSION`, release notes, global indexes) in parallel feature branches.
   - **Wave 2 — Context-Isolated IV&V (`verifier`)**: Run an independent verifier session with zero author monologue on the diff + black-box harness / boundary probes.
   - **Wave 3 — Serial Closeout & Release (`platform` + `verifier`)**: Merge PRs bottom-up (`kernel -> stream -> platform`), then run version bumps, deployment, and live verification evidence serially.

## 6. CI Sharding & Preemptive PR Merge Protocol (`ci_gate`, ADR 0017)

Orthogonal domains isolate **Git write scopes**, not necessarily acyclic runtime import graphs. To match four-wave parallel development throughput without weakening default-branch regression guarantees, `.fleet-kit.json` supports an opt-in `ci_gate` block powered by `packages/fleet_core/ci_gate.py` (`fleet-ci-gate`) and three Composite Actions (`actions/ci-plan@v1`, `actions/ci-shard@v1`, `actions/ci-verify@v1`):

1. **Three-dot merge-base planning (`actions/ci-plan@v1`)**: Computes `git diff --name-only --no-renames <merge-base> <head>` across `pull_request` and `merge_group` events so unrelated commits on `main` never falsely escalate documentation PRs (`docs_globs`) or activate unrelated heavy `routes`. Missing/shallow refs, empty diffs, or zero matched `docs_test_pattern` files fail closed to `tier=full`.
2. **LPT horizontal sharding (`actions/ci-shard@v1`)**: Deterministically balances test files across `N` parallel runners (`100%` union completeness, `0` overlaps) using configured `weights` and file-size fallback while running packaging/frontend jobs in parallel.
3. **Aggregated JUnit gate (`actions/ci-verify@v1`)**: Aggregates all shard JUnit XML reports inside the consumer's terminal required check job (preserving exact GitHub Ruleset status check names such as `verify`) and enforces `upstream_ok == true`, `failed == 0`, `sum(passed) >= floor`, and `sum(skipped) <= max_skipped`.
4. **Pre-push fast gate & 2.5m preemptive review coalescing**: Run local lint, policy checks, targeted single-worker tests, and any required `V1` audit *before* marking a PR Ready; after opening a Ready PR, check advisory review (`Devin Review`) around `T ≈ 2.5 min` in parallel with CI and coalesce fixes + `origin/main` sync into a single preempting push instead of waiting for stale CI runs to finish back-to-back.
