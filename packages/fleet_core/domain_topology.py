"""Classify repository paths and enforce disjoint domain ownership."""

if __name__ == "__main__" and not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "fleet_core"


import argparse
import json
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path, PureWindowsPath

from .config import FleetConfigError, glob_to_regexp, load_fleet_config, normalize_posix


def _git(repo, *args, optional=False):
    p = subprocess.run(
        ["git", "-c", "core.quotepath=off", *args], cwd=repo, capture_output=True, check=False
    )
    if p.returncode:
        if optional:
            return None
        raise FleetConfigError(p.stderr.decode(errors="replace").strip() or "git command failed")
    return os.fsdecode(p.stdout)


def default_ref(repo, branch):
    if not branch:
        return None
    remote = "origin/" + branch
    if _git(repo, "rev-parse", "--verify", "--end-of-options", remote + "^{commit}", optional=True):
        return remote
    return branch


def _changed(repo, base, committed_only, enforce, cfg=None):
    if base is None:
        base = default_ref(repo, (cfg or {}).get("default_branch"))
    if base is not None:
        if not base.strip():
            raise FleetConfigError("--base requires a non-empty git ref")
        refs = [base]
    else:
        head = _git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD", optional=True)
        default = _git(
            repo, "config", "--local", "--get", "serverPolicy.defaultBranch", optional=True
        )
        refs = [head] if head else []
        if default:
            refs.extend(["origin/" + default.strip(), default])
        refs.extend(["origin/main", "main", "origin/master", "master"])
    paths = set()
    for ref in refs:
        mb = _git(repo, "merge-base", "--", ref.strip(), "HEAD", optional=True)
        if mb:
            paths.update(
                _git(
                    repo, "diff", "--no-renames", "--name-only", "-z", mb.strip(), "HEAD", "--"
                ).split("\0")
            )
            break
    else:
        if base is not None:
            raise FleetConfigError(f"cannot resolve merge-base for --base {base!r}")
        if enforce:
            raise FleetConfigError("cannot resolve default branch merge-base for --enforce")
    if not committed_only:
        status = iter(_git(repo, "status", "--porcelain=v1", "-z", "-uall").split("\0"))
        for entry in status:
            paths.add(entry[3:])
            if "R" in entry[:2] or "C" in entry[:2]:
                paths.add(next(status, ""))
    return sorted(paths - {""})


def _ownership(topo, paths):
    def patterns(globs):
        return [glob_to_regexp(g) for g in globs or []]

    domains = {
        k: (patterns(d["globs"]), patterns(d.get("exclude"))) for k, d in topo["domains"].items()
    }
    serial = patterns(topo.get("serial_paths"))
    for path in paths:
        # Git paths are POSIX: a literal backslash is not a directory separator.
        name = normalize_posix(path) if "\\" not in path else path.removeprefix("./")
        hits = [
            k
            for k, (inc, exc) in domains.items()
            if any(r.fullmatch(name) for r in inc) and not any(r.fullmatch(name) for r in exc)
        ]
        yield path, hits, any(r.fullmatch(name) for r in serial)


def classify_paths(topo, paths):
    """Classify changed paths against a validated domain_topology section."""
    counts = Counter()
    serial, unmapped, overlaps = [], [], []
    paths = sorted(paths)
    for path, hits, hotspot in _ownership(topo, paths):
        counts.update(hits)
        if not hits:
            unmapped.append(path)
        if len(hits) > 1:
            overlaps.append({"file": path, "domains": hits})
        if hotspot:
            serial.append(path)
    specs = topo["domains"]
    touched = [k for k in specs if counts[k]]

    def role(name):
        return set(topo.get(name + "_domains", [k for k, d in specs.items() if d["role"] == name]))

    kernel = role("kernel")
    nonverifier = set(touched) - role("verifier")
    has_kernel = bool(kernel.intersection(touched))
    waves = len(nonverifier) >= 2 or (has_kernel and bool(nonverifier - kernel))
    verify = dict.fromkeys(cmd for k in touched for cmd in specs[k].get("verify") or [])
    return dict(
        changed_count=len(paths),
        touched_domains=touched,
        counts={k: counts[k] for k in touched},
        touched_kernel=has_kernel,
        kernel_contract_advisory=has_kernel and not waves,
        touched_serial=serial,
        unmapped=unmapped,
        overlaps=overlaps,
        dispatch_mode="four-wave" if waves else "single-session",
        recommended_verify=list(verify),
    )


def _literal_paths(repo, paths):
    """Require one canonical spelling for each repo-relative file (including new files)."""
    root = repo.resolve()
    names = set()
    for name in paths:
        path = Path(name)
        if (
            not name
            or path.as_posix() != name
            or path.is_absolute()
            or PureWindowsPath(name).drive
            or name == "."
            or ".." in path.parts
            or ".git" in path.parts
            or any(c in name for c in ("*", "?", "\\", "\x00", "\r", "\n"))
            or (root / path).is_symlink()
            or (root / path).is_dir()
            or (root / path.parent).resolve() != root / path.parent
        ):
            raise FleetConfigError("expected a canonical repo-relative file, not a glob or alias")
        names.add(name)
    if not names or any(str(parent) in names for name in names for parent in Path(name).parents):
        raise FleetConfigError("expected distinct file locations, not empty or nested paths")
    return names


def _unique_fields(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise FleetConfigError("duplicate JSON field in plan")
    return obj


def _classify_plan(repo, topo, paths, raw):
    result = classify_paths(topo, paths)
    candidates = _literal_paths(repo, paths)
    if result["unmapped"] or result["overlaps"]:
        raise FleetConfigError("all candidates need exactly one domain owner")
    try:
        plan = json.loads(sys.stdin.read() if raw == "-" else raw, object_pairs_hook=_unique_fields)
    except json.JSONDecodeError as exc:
        raise FleetConfigError(f"invalid plan JSON: {exc.msg}") from exc
    if not isinstance(plan, dict) or plan.keys() != {"high_risk", "kernel_contract", "slices"}:
        raise FleetConfigError("plan requires exactly high_risk, kernel_contract and slices")
    if not all(type(plan[k]) is bool for k in ("high_risk", "kernel_contract")):
        raise FleetConfigError("high_risk and kernel_contract must be booleans")
    if not isinstance(plan["slices"], list):
        raise FleetConfigError("slices must be an array")
    if plan["kernel_contract"] and not result["touched_kernel"]:
        raise FleetConfigError("kernel_contract requires a kernel candidate")

    assigned, outcomes = set(), set()
    conflict = None
    for item in plan["slices"]:
        if not isinstance(item, dict) or item.keys() != {"outcome", "acceptance", "paths"}:
            raise FleetConfigError("each slice requires exactly outcome, acceptance and paths")
        if not all(isinstance(item[k], str) and item[k].strip() for k in ("outcome", "acceptance")):
            raise FleetConfigError("each slice needs a named deliverable and acceptance criterion")
        files = item["paths"]
        if (
            not isinstance(files, list)
            or not files
            or not all(isinstance(f, str) and f in candidates for f in files)
        ):
            raise FleetConfigError("slice paths must be a nonempty list of literal candidate files")
        outcome = " ".join(item["outcome"].split()).casefold()
        if outcome in outcomes:
            conflict = "duplicate-outcome"
        elif assigned.intersection(files):
            conflict = "overlapping-paths"
        elif set(result["touched_serial"]).intersection(files):
            conflict = "serial-paths"
        outcomes.add(outcome)
        assigned.update(files)

    if (
        len(outcomes) >= 2
        and plan["kernel_contract"]
        and classify_paths(topo, assigned)["touched_kernel"]
    ):
        conflict = "kernel-contract-paths"
    parallel = len(outcomes) >= 2 and conflict is None
    return {
        **result,
        "dispatch_mode": "four-wave" if parallel else "single-session",
        "dispatch_reason": conflict or ("independent-slices" if parallel else "single-output"),
        "contract_first": plan["kernel_contract"],
        "v1_required": (
            result["dispatch_mode"] == "four-wave"
            or parallel
            or plan["high_risk"]
            or plan["kernel_contract"]
        ),
        "coordinator_paths": sorted(candidates - assigned if parallel else candidates),
    }


def _inventory(topo, repo):
    files = list(filter(None, _git(repo, "ls-files", "-z").split("\0")))
    counts = Counter()
    orphans, overlaps = [], []
    for path, hits, _ in _ownership(topo, files):
        if len(hits) == 1:
            counts[hits[0]] += 1
        elif hits:
            overlaps.append(f"  overlap: {path} -> [{', '.join(hits)}]")
        elif topo.get("require_full_coverage", True):
            orphans.append(f"  orphan: {path}")
    return len(files), counts, orphans, overlaps


def check_topology_self(topo, repo):
    n, counts, orphans, overlaps = _inventory(topo, repo)
    errors = []
    for group, why in [
        (orphans, "are not owned by any domain"),
        (overlaps, "match multiple domains (add exclude or narrow globs)"),
    ]:
        if group:
            errors.append(f"{len(group)} tracked file(s) {why}:")
            errors.extend(group[:30])
            if len(group) > 30:
                errors.append(f"  ... and {len(group) - 30} more")
    if errors:
        raise FleetConfigError("\n".join(errors))
    tally = ", ".join(f"{k}={counts[k]}" for k in topo["domains"])
    size = len(topo["domains"])
    return f"domain-topology: self-check ok ({n} tracked files across {size} domains: {tally})"


def enforce_write_scope(topo, paths, allow, allow_serial=False):
    """Return every write-scope violation; serial permission never widens domain scope."""
    if not allow or set(allow) - topo["domains"].keys():
        raise FleetConfigError("invalid domain allow list")
    violations = []
    for path, hits, serial in _ownership(topo, paths):
        if not hits:
            violations.append(f"unmapped file outside declared domains: {path}")
            continue
        if set(hits) - set(allow):
            violations.append(
                f"out-of-scope write: {path} belongs to [{', '.join(hits)}]"
                f" (allowed: [{', '.join(allow)}])"
            )
        if serial and not allow_serial:
            violations.append(
                "serial hotspot write blocked (pass --allow-serial only in serial "
                f"closeout/release PRs): {path}"
            )
    return violations


def render_summary(topo, repo):
    _, counts, _, _ = _inventory(topo, repo)
    rows = [
        "| Domain | Role | Tracked Files | Summary | Default Verification |",
        "| :--- | :--- | ---: | :--- | :--- |",
    ]
    for k, d in topo["domains"].items():
        verify = "<br>".join(f"`{v}`" for v in d.get("verify") or []) or "—"
        rows.append(f"| `{k}` | {d['role']} | {counts[k]} | {d['summary'].strip()} | {verify} |")
    if serial := topo.get("serial_paths"):
        rows.append(
            "\nSerial hotspot paths (single-writer): " + ", ".join(f"`{p}`" for p in serial)
        )
    return "\n".join(rows)


def _report(result):
    owners = ", ".join(f"{k}({v})" for k, v in result["counts"].items()) or "none"
    print(
        f"domain-topology: classify ({result['changed_count']} file(s)) -> domains=[{owners}] "
        f"kernel={str(result['touched_kernel']).lower()} serial={len(result['touched_serial'])} "
        f"dispatch={result['dispatch_mode']}"
    )
    if "dispatch_reason" in result:
        print(
            f"  reason={result['dispatch_reason']} v1_required={result['v1_required']} "
            f"contract_first={result['contract_first']}"
        )
        print("  coordinator-only paths: " + (", ".join(result["coordinator_paths"]) or "none"))
    elif result["kernel_contract_advisory"]:
        print(
            "  advisory: kernel domain touched; if downstream contracts/schemas change, "
            "merge this PR first as Wave 0 before parallel waves"
        )
    for field, label in [
        ("touched_serial", "serial hotspots touched"),
        ("unmapped", "unmapped files"),
    ]:
        if result[field]:
            print(f"  {label}: {', '.join(result[field])}")
    if result["recommended_verify"]:
        print("  recommended verify:")
        for cmd in result["recommended_verify"]:
            print(f"    - {cmd}")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(allow_abbrev=False)
    modes = p.add_mutually_exclusive_group(required=True)
    for mode in ("self-check", "summary", "classify", "enforce"):
        modes.add_argument("--" + mode, action="store_true")
    p.add_argument("--repo", type=Path, default=Path(os.getenv("FLEET_REPO_ROOT", ".")))
    p.add_argument("--config", default=".fleet-kit.json")
    p.add_argument(
        "--plan-json", help="classify using coordinator-supplied slice evidence (- for stdin)"
    )
    p.add_argument(
        "--allow-path",
        action="append",
        help="also restrict real writes to this literal file (repeatable)",
    )
    inputs = p.add_mutually_exclusive_group()
    inputs.add_argument("--path", action="append", help="literal candidate filename (repeatable)")
    inputs.add_argument("--paths", nargs="?", const="")
    for key in ("base", "allow"):
        p.add_argument("--" + key, nargs="?", const="")
    for key in ("committed-only", "allow-serial", "json"):
        p.add_argument("--" + key, action="store_true")
    try:
        a = p.parse_args(argv)
        if a.path is not None and not a.classify:
            raise FleetConfigError("--path requires --classify")
        if a.plan_json is not None and not a.classify:
            raise FleetConfigError("--plan-json requires --classify")
        if a.allow_path and (not a.enforce or a.paths is not None or a.committed_only):
            raise FleetConfigError("--allow-path requires --enforce on the complete Git change set")
        cfg = load_fleet_config(a.repo, a.config)
        topo = cfg.get("domain_topology")
        if topo is None:
            if a.enforce or a.summary or a.plan_json is not None:
                raise FleetConfigError(f'"domain_topology" is not configured in {a.config}')
            print(f"domain-topology: skipped (no domain_topology in {a.config})")
        elif a.self_check:
            print(check_topology_self(topo, a.repo))
        elif a.summary:
            print(render_summary(topo, a.repo))
        else:
            allow = [s.strip() for s in (a.allow or "").split(",") if s.strip()]
            if a.enforce and (not allow or set(allow) - topo["domains"].keys()):
                print(
                    "domain-topology: --enforce requires --allow with declared domains",
                    file=sys.stderr,
                )
                return 2
            if a.path is not None:
                paths = sorted(set(a.path))
            elif a.paths is not None:
                paths = sorted(s.strip() for s in a.paths.split(",") if s.strip())
            else:
                paths = _changed(a.repo, a.base, a.committed_only, a.enforce, cfg)
            if a.enforce:
                errors = enforce_write_scope(topo, paths, allow, a.allow_serial)
                if a.allow_path:
                    allowed = _literal_paths(a.repo, a.allow_path)
                    errors.extend(
                        f"path outside assigned slice: {p}" for p in sorted(set(paths) - allowed)
                    )
                if errors:
                    raise FleetConfigError(
                        f"enforce failed with {len(errors)} violation(s):\n  - "
                        + "\n  - ".join(errors)
                    )
                print(
                    f"domain-topology: enforce ok ({len(paths)} changed file(s) "
                    f"within [{', '.join(allow)}])"
                )
            else:
                result = (
                    _classify_plan(a.repo, topo, paths, a.plan_json)
                    if a.plan_json is not None
                    else classify_paths(topo, paths)
                )
                if a.json:
                    print(json.dumps(result, ensure_ascii=False, indent=2))
                else:
                    _report(result)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
    except (FleetConfigError, OSError) as exc:
        print(f"domain-topology: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
