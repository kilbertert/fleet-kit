---
status: accepted
---

# Zero-Copy CI Tiering, LPT Sharding, Aggregated JUnit Gate, and Preemptive Review Protocol

## Context

Repositories that adopt `domain_topology` (`ADR 0016`) parallelize implementation across disjoint worktrees, but empirical telemetry from `AI-Ops` (`#1859`–`#1884`) showed that merge lead-time was still bottlenecked by three recurring CI and lifecycle patterns:

1. **Monolithic single-runner test execution**: running 5,700+ tests serially on a single 4-vCPU hosted runner took 5–7 minutes per run (88%–91% of total CI wall-clock), even on public repositories with 20 free concurrent GitHub-hosted job slots.
2. **Two-dot diff pollution & hardcoded bash routing**: comparing `git diff $PR_BASE $PR_HEAD` instead of three-dot merge-base diff caused unrelated commits advancing on `main` to falsely escalate pure documentation PRs (`llmdoc/**/*.mdx`, `.spec/**`) into full builds and pull heavy Docker images; meanwhile, copying routing/sharding/JUnit scripts into every consumer repo would recreate template drift (`ADR 0015`).
3. **Serialized advisory review loops**: agents routinely opened Ready PRs and blocked on `gh pr checks --watch` for 6+ minutes before inspecting advisory review comments (`Devin Review`, which arrives in ~2.5 minutes) or `origin/main` drift, causing 2.3–4.0 back-to-back full CI runs per PR (`cancelled = 0`).

At the same time, static AST import analysis proved that file-ownership domains (`writeScope`) are **not** acyclic runtime call graphs — skipping cross-domain tests before merging to `main` would silently break the default branch.

## Decision

1. **Extend `.fleet-kit.json` (`fleet.config/v1`, opt-in, backward compatible) with `ci_gate`**:
   - `docs_globs` and optional `docs_test_pattern` (for documentation-only tier selection with fail-closed escalation when 0 test files match);
   - `routes`: declarative path-glob map activating optional heavy suites or parallel frontend/build checks;
   - `sharding`: `shards` (`1..16`), `test_roots`, `include` glob, and optional `weights` map for deterministic LPT (Longest-Processing-Time) greedy balancing;
   - `junit_gate`: aggregated `full_floor`, `docs_floor`, and `max_skipped` ceilings.
2. **Add zero-dependency Node 22 CLI `packages/policy-gate/ci-gate.mjs` (`fleet-ci-gate`)**:
   - `--self-check`: integrated automatically into `packages/policy-gate/policy-gate.mjs` when `ci_gate` is declared;
   - `--plan`: computes three-dot merge-base diff (`git merge-base <base> <head>` + `git diff --name-only --no-renames <mergeBase> <head>`), supporting both `pull_request` and `merge_group` events, failing closed to `tier=full` + all routes enabled whenever refs are missing, shallow, or empty, or when `docs_test_pattern` matches 0 test files;
   - `--shard-files`: partitions discovered test files disjointly (`0` overlaps, `100%` union completeness) using LPT greedy balancing;
   - `--verify-junit`: parses 1..N JUnit XML reports with zero external dependencies, checks `upstream_ok`, `failed == 0`, `sum(passed) >= floor`, and `sum(skipped) <= max_skipped`, and emits a Markdown summary to `$GITHUB_STEP_SUMMARY`.
3. **Publish three Composite Actions under `@v1`** (plus `merge_group` base SHA fallback in `actions/policy-gate/action.yml`):
   - `actions/ci-plan@v1`
   - `actions/ci-shard@v1`
   - `actions/ci-verify@v1`
   Using Composite Actions rather than a monolithic Reusable Workflow preserves the caller repository's exact GitHub Ruleset required check name (such as `verify`) without Ruleset edits and lets each consumer keep its own language/container build steps.
4. **Codify the Pre-Push Fast Gate & Preemptive Review Coalescing Protocol** in `skills/domain-dispatch/SKILL.md` and `docs/DOMAIN-DISPATCH.md`:
   - Run a <15s local fast gate (format/lint + policy gate + targeted single-worker tests + context-isolated `V1` check on high-risk diffs) before marking a PR Ready;
   - Poll advisory review (`Devin Review`) around ~2.5m concurrently with CI rather than waiting for full CI completion first, coalescing fixes and `origin/main` sync into one push so `cancel-in-progress: true` preempts stale runs.

## Alternatives Considered

- **Run only changed-domain unit tests on PR merge gates**: Strongest case is reducing CI compute by 70%+ on single-domain PRs. Rejected because `domain_topology` partitions file write scopes, not acyclic runtime imports; skipping other domains on the final merge gate allows cross-domain regressions onto `main`. Horizontal sharding delivers comparable wall-clock speedup (~4–5x) while retaining 100% full-suite coverage.
- **Ship a single Reusable Workflow replacing consumer `ci.yml` files**: Strongest case is minimizing caller YAML to ~10 lines. Rejected because GitHub Actions prefixes Reusable Workflow check names (`caller / callee`), breaking existing `required_status_checks` (`verify`) in GitHub Rulesets, and consumer repos vary widely in packaging/frontend/container steps.
- **Enable GitHub Merge Queue unconditionally before sharding**: Strongest case is eliminating manual `Merge main` syncs under `strict_required_status_checks_policy`. Rejected as the first step because single-session PRs (~75% of daily traffic) would pay 2x full CI latency without tiered queue gates, and workflows first need `merge_group` event compatibility (which this ADR prepares cleanly).

## Consequences

- **Easier**: Any repository in the fleet can adopt three-dot diff tiering, LPT multi-runner test sharding, multi-XML floor verification, and `merge_group`-ready policy gating by adding a `ci_gate` block to `.fleet-kit.json` and calling `actions/ci-{plan,shard,verify}@v1` with zero copied scripts.
- **Harder / Capped**: Consumer workflows using sharded jobs must wire the terminal required gate job with `if: always() && needs.plan.result != 'skipped' && !cancelled()` and pass `upstream_ok` explicitly to `actions/ci-verify@v1` so upstream job failures always turn the required check red while Draft PRs stay cleanly skipped.
