---
status: accepted
---

# Refocus afk-bootstrap as fleet-kit: Zero-Copy Deterministic Governance Suite

## Context

`kilbertert/afk-bootstrap` (up to `legacy-afk-1.7.39`) distributed ~55 `.sandcastle/*`
scripts and 9 GitHub Actions workflows by copying them into consumer repositories
and patching them via a 266 KB bash migration script (`upgrade-afk.sh`).

An empirical audit on 2026-11-28 across all three adopting repositories (`AI-Ops`,
`genesis-evidence`, `Health-Flow`) showed:
- Heavyweight AFK coding/review sandbox workflows (`agent-implement*`, `agent-review`,
  `agent-update-branch`, `architecture-review`) produced zero merged PRs in the last
  1–3 months while generating 75%–100% failure or cancellation noise.
- Every daily high-value gate (`CI`, `Workflow policy`/ADR checks, `Spec Tree`,
  `Doc Lifecycle`, `GitLab Mirror`, PR branch hygiene) is 100% deterministic and
  does not depend on `@ai-hero/sandcastle`, Docker sandboxes, or LLMs.

## Decision

1. Rename `kilbertert/afk-bootstrap` in-place to `kilbertert/fleet-kit`, preserving
   the legacy baseline at read-only tag `legacy-afk-1.7.39`.
2. Refocus `fleet-kit` as a **100% deterministic, zero-copy cross-repository
   governance and delivery suite** organized into independent opt-in modules under
   floating major tag `@v1`:
   - `packages/doc-gc` + `.github/workflows/doc-lifecycle.yml` (Reusable Workflow)
   - `packages/policy-gate` + `actions/policy-gate` (Composite Action preserving
     exact GitHub Ruleset status check name `Workflow policy`)
   - `.github/workflows/spec-tree.yml` (Reusable Workflow)
   - `.github/workflows/gitlab-mirror.yml`, `cleanup-closed-pr-branch.yml`,
     `sync-open-prs.yml` (Reusable Workflows)
3. Consumer repositories keep only declarative config (`docs/doc-lifecycle.json`,
   `.fleet-kit.json`) and thin ~15–25 line caller workflows; platform code is never
   copied into consumer repositories.
4. Keep legacy `scaffold/` and `upgrade-afk.sh` frozen during Phase 1–2 migration
   and remove them completely once all adopting repositories drop `.sandcastle/`.

## Consequences

- Eliminates template drift and removes the need for anchor-patching upgrade scripts.
- Non-AFK repositories (including repos with no `llmdoc/` or `docs/adr/`) can adopt
  individual modules such as `Doc-GC` in minutes.
- Any future reintroduction of unattended CI AI execution requires a fresh,
  evidence-backed ADR rather than retaining unused sandbox scaffolding.
