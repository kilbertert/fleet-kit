"""Check committed trees with a separate kernel, never candidate commands."""

if __name__ == "__main__" and not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "fleet_core"


import argparse
import sys
from pathlib import Path

from . import arch_fitness, domain_topology, revision
from .config import PROFILES, FleetConfigError, glob_to_regexp, load_fleet_config, require_profile
from .gate_integrity import scan_diff_for_gate_integrity

_CONTROL = (
    ".fleet-kit.json",
    ".gitlab-ci.yml",
    ".gitlab/**",
    "ci/**",
    "**/.gitattributes",
    "**/.gitmodules",
)


def _check_policy(root, target, profile):
    cfg = load_fleet_config(root, required=True)
    if profile is not None:
        require_profile(cfg, target=target, profile=profile)
    topology = cfg.get("domain_topology", {})
    spec = cfg.get("architecture", {}).get("python_imports", {})
    if cfg.get("default_branch") != target:
        raise FleetConfigError("configuration does not match protected target")
    if not topology.get("domains") or not topology.get("require_full_coverage"):
        raise FleetConfigError("mandatory topology requires full ownership")
    if not spec.get("src_roots") or not spec.get("acyclic", True) or not spec.get("rules"):
        raise FleetConfigError("mandatory import policy is incomplete")
    return topology, spec


def _require_owners(topo, files, profile):
    ownership = domain_topology.classify_paths(topo, files)
    if ownership["unmapped"] or ownership["overlaps"]:
        raise FleetConfigError("unmapped or overlapping ownership in committed inventory")
    if profile is not None and (
        set(ownership["touched_domains"]) != topo["domains"].keys()
        or not ownership["touched_serial"]
    ):
        raise FleetConfigError("domain or serial boundary has no tracked paths")


def _admit_scope(topo, files, changed, reviewed, profile):
    _require_owners(topo, files, profile)
    delta = domain_topology.classify_paths(topo, changed)
    if delta["unmapped"] or delta["overlaps"]:
        raise FleetConfigError("unmapped or overlapping changed paths")
    if not reviewed:
        verification = {k for k, v in topo["domains"].items() if v["role"] == "verifier"}
        domains = set(delta["touched_domains"]) - verification
        if len(domains) > 1:
            raise FleetConfigError("multiple development domains require reviewed integration")
        if delta["touched_serial"]:
            raise FleetConfigError("serial paths require reviewed integration")
        errors = domain_topology.enforce_write_scope(topo, changed, sorted(domains | verification))
        if errors:
            raise FleetConfigError(errors[0])
    return delta["touched_domains"]


def _require_imports(candidate, policy, before, check_declarations):
    errors = arch_fitness.python_imports(
        candidate, policy, projected=True, baseline=before, check_declarations=check_declarations
    )
    if errors:
        raise FleetConfigError(errors[0])


def _committed_inputs(repo, target, head):
    ref = "refs/remotes/origin/" + target
    revision.git(repo, "check-ref-format", ref)
    base = revision.commit(repo, ref)
    if revision.commit(repo, "HEAD") != head:
        raise FleetConfigError("CI head does not match checkout")
    if revision.git(repo, "merge-base", base, head).decode().strip() != base:
        raise FleetConfigError("current target must be an ancestor of the candidate")
    old = revision.inventory(repo, base)
    new = revision.inventory(repo, head)
    return base, old, new


def check_candidate(repo, *, target, head, locks=(), reviewed_pair=None, profile=None):
    """Trust the job's literal selection only, never MR labels, trailers or repository commands."""
    repo = Path(repo)
    base, old, new = _committed_inputs(repo, target, head)
    changed = {p for p in old.keys() | new.keys() if old.get(p) != new.get(p)}
    reviewed = reviewed_pair == f"{base}:{head}"
    protected = [glob_to_regexp(g) for g in (*_CONTROL, *locks)]
    if not reviewed and any(rx.fullmatch(k) for k in changed for rx in protected):
        raise FleetConfigError("change to a protected control requires separate review")
    if any(new[p][0] not in ("100644", "100755") for p in changed & new.keys()):
        raise FleetConfigError("new linked or nested source is not admissible")
    with revision.sources(repo, old) as before, revision.sources(repo, new) as candidate:
        topo, spec = _check_policy(candidate, target, profile)
        policies = [spec]
        if ".fleet-kit.json" in old:
            prior_topo, prior = _check_policy(before, target, profile)
            if not reviewed and (prior_topo != topo or prior != spec):
                raise FleetConfigError("unreviewed policy change")
            if prior != spec:
                policies.append(prior)
        elif not reviewed:
            raise FleetConfigError("protected policy is missing")
        touched = _admit_scope(topo, new, changed, reviewed, profile)
        for policy in policies:
            _require_imports(candidate, policy, before, profile is not None and policy is spec)
    # File attributes must not turn a source patch into a binary summary.
    # The integrity scanner also needs unchanged import aliases before the hunk.
    diff = revision.git(
        repo,
        "diff",
        "--text",
        "--unified=100000000",
        "--no-renames",
        "--no-ext-diff",
        "--no-textconv",
        base,
        head,
        "--",
    )
    messages = revision.git(repo, "log", "--format=%B", "-z", f"{base}..{head}", "--")
    integrity = scan_diff_for_gate_integrity(
        diff.decode(errors="replace"), commit_messages=messages.decode(errors="replace").split("\0")
    )
    if not integrity.ok:
        raise FleetConfigError(f"gate integrity finding: {integrity.findings[0].rule}")
    return (
        f"target={base} head={head} files={len(new)} "
        f"changed={len(changed)} domains={','.join(touched)}"
        + (f" profile={profile}" if profile else "")
    )


def main(argv=None):
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--repo", default=".")
    parser.add_argument("--target", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--lock", dest="locks", action="append", default=[])
    parser.add_argument("--reviewed-pair")
    parser.add_argument("--profile", choices=PROFILES)
    args = parser.parse_args(argv)
    try:
        receipt = check_candidate(**vars(args))
    except (ValueError, OSError, SyntaxError) as exc:
        print(f"fleet-mr: rejected ({type(exc).__name__}): {exc}", file=sys.stderr)
        return 1
    print("fleet-mr: accepted", receipt)
    return 0


if __name__ == "__main__":
    sys.exit(main())
