"""Run the repository's policy checks in order, stopping on the first failure."""

if __name__ == "__main__" and not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "fleet_core"


import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

from . import arch_fitness, ci_gate, conflict_surface, domain_topology, workspace_hygiene
from .adr_check import run_adr_check
from .config import FleetConfigError, load_fleet_config


def _bash_executable() -> str:
    if os.name == "nt":
        for env_key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base = os.getenv(env_key)
            if not base:
                continue
            for rel in ("Git/bin/bash.exe", "Git/usr/bin/bash.exe", "Programs/Git/bin/bash.exe"):
                candidate = Path(base) / rel
                if candidate.is_file():
                    return str(candidate)
        found = shutil.which("bash")
        if found and not found.lower().endswith(r"\system32\bash.exe"):
            return found
    return shutil.which("bash") or "bash"


def run_policy_gate(repo=None, base=None, *, all=False, config=".fleet-kit.json") -> int:
    repo = Path(repo if repo is not None else os.getenv("FLEET_REPO_ROOT", "."))
    if base is None:
        base = os.getenv("FLEET_ADR_BASE", os.getenv("AFK_ADR_BASE"))
    try:
        cfg = load_fleet_config(repo, config)
        if cfg:
            print(
                f"policy-gate: config ok ({config}, ref={cfg['fleet_kit_ref']}, "
                f"consensus={cfg['consensus_compatibility']})"
            )
        policy = cfg.get("policy_gate", {})
        if base is None:
            base = domain_topology.default_ref(repo, cfg.get("default_branch"))
        if policy.get("adr_check", (repo / "docs/adr").exists()):
            if not all and not base:
                raise FleetConfigError(
                    "ADR check is enabled but neither --base nor --all was provided"
                )
            if run_adr_check(
                repo,
                None if all else base,
                all=all,
                require_decision_skeleton=bool(policy.get("adr_require_decision_skeleton", False)),
            ):
                return 1
        if "domain_topology" in cfg:
            print(domain_topology.check_topology_self(cfg["domain_topology"], repo))
            if base and domain_topology.main(
                [
                    "--repo",
                    str(repo),
                    "--config",
                    config,
                    "--classify",
                    "--base",
                    base,
                    "--committed-only",
                ]
            ):
                print(
                    "policy-gate: topology classification unavailable; "
                    "continuing with policy checks",
                    file=sys.stderr,
                )
        if "ci_gate" in cfg:
            settings = ci_gate.settings(cfg["ci_gate"])
            ci_gate.self_check(repo, settings)
            print(f"ci-gate: self-check ok ({ci_gate.schema_summary(settings)})")
        if "conflict_surface" in cfg and (
            errors := conflict_surface.check(repo, cfg["conflict_surface"])
        ):
            raise FleetConfigError("\n".join(errors))
        hygiene_policy = policy.copy()
        hygiene_policy.setdefault("forbidden_tracked_paths", [".sdlc-run", ".cache/sdlc"])
        hygiene_policy.setdefault("workspace_skills", "auto")
        hygiene_policy.setdefault("lessons_check", (repo / "LESSONS.md").is_file())
        if errors := workspace_hygiene.check(repo, hygiene_policy, base, all=all):
            raise FleetConfigError("\n".join(errors))
        if "architecture" in cfg and (errors := arch_fitness.check(repo, cfg["architecture"])):
            raise FleetConfigError("\n".join(errors))
        bash = _bash_executable()
        for cmd in policy.get("custom_checks", []):
            print(f"policy-gate: running custom check: {cmd}", flush=True)
            code = subprocess.run([bash, "-euo", "pipefail", "-c", cmd], cwd=repo).returncode
            if code:
                print(f"policy-gate: custom check failed ({code}): {cmd}", file=sys.stderr)
                return code if code > 0 else 1
    except (ValueError, OSError) as exc:
        print(f"policy-gate: {exc}", file=sys.stderr)
        return 1
    print("policy-gate: all checks passed")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(allow_abbrev=False)
    p.add_argument("--repo")
    p.add_argument("--config", default=".fleet-kit.json")
    p.add_argument("--base", nargs="?", const="")
    p.add_argument("--all", action="store_true")
    try:
        return run_policy_gate(**vars(p.parse_args(argv)))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)


if __name__ == "__main__":
    sys.exit(main())
