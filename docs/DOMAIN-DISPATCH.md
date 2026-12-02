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

## 5. Assignment uses deliverables, not the number of domains

For a live decision the coordinator supplies `--plan-json <JSON>` (or `--plan-json -` for stdin) to `--classify`. The required object has boolean `high_risk` and `kernel_contract` fields and a `slices` list. A proposed slice has a distinct `outcome`, an observable `acceptance` criterion and its literal repository-relative `paths` from the candidate set. For candidate filenames containing a comma, repeat `--path <literal>` rather than splitting a CSV list. Describe only outcomes that can be accepted without a future sibling fix. For one combined change, pass an empty list. A route and the operation guide updated alongside it usually form one outcome.

`dispatch_mode` selects one author or parallel writers; `contract_first` orders dependent work; `v1_required` orders independent verification. Risk and pre-existing verification obligations survive a reduction in author count. Colliding worker files or a serial hotspot assigned to a worker keep the proposal serial. For parallel work, the coordinator owns unassigned files. When a kernel contract must land first, keep kernel paths out of worker assignments and replan on the merged base before dispatch. In the actual worker worktree, run `--repo . --enforce --base <base> --allow <domains>` with one `--allow-path <file>` per assigned file: a domain check alone cannot separate two writers inside one domain.

The installed `domain-dispatch` skill describes the sequence. An invalid plan or an unavailable live planner cannot authorize writers. Plain `--classify` remains the legacy path hint for CI and existing consumers. No samples, state store or release toggle are required.

## 6. CI Sharding & Preemptive PR Merge Protocol (`ci_gate`, ADR 0017)

Orthogonal domains isolate **Git write scopes**, not necessarily acyclic runtime import graphs. To match four-wave parallel development throughput without weakening default-branch regression guarantees, `.fleet-kit.json` supports an opt-in `ci_gate` block powered by `packages/fleet_core/ci_gate.py` (`fleet-ci-gate`) and three Composite Actions (`actions/ci-plan@v1`, `actions/ci-shard@v1`, `actions/ci-verify@v1`):

1. **Three-dot merge-base planning (`actions/ci-plan@v1`)**: Computes `git diff --name-only --no-renames <merge-base> <head>` across `pull_request` and `merge_group` events so unrelated commits on `main` never falsely escalate documentation PRs (`docs_globs`) or activate unrelated heavy `routes`. Missing/shallow refs, empty diffs, or zero matched `docs_test_pattern` files fail closed to `tier=full`.
2. **LPT horizontal sharding (`actions/ci-shard@v1`)**: Deterministically balances test files across `N` parallel runners (`100%` union completeness, `0` overlaps) using configured `weights` and file-size fallback while running packaging/frontend jobs in parallel.
3. **Aggregated JUnit gate (`actions/ci-verify@v1`)**: Aggregates all shard JUnit XML reports inside the consumer's terminal required check job (preserving exact GitHub Ruleset status check names such as `verify`) and enforces `upstream_ok == true`, `failed == 0`, `sum(passed) >= floor`, and `sum(skipped) <= max_skipped`.
4. **Pre-push fast gate and event-first review**: Run local lint, policy checks, targeted single-worker tests and any required independent verification before Ready. At Ready inspect both review and CI; process review feedback or a failed required check as soon as it arrives. Reconcile missed notifications with a bounded status check. Coalesce verified fixes and required base updates; no change means no push. Require the current candidate to pass its gates.
