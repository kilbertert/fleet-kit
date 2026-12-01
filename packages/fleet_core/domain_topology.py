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
from pathlib import Path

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


def _changed(repo, base, committed_only, enforce):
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
    if result["kernel_contract_advisory"]:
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
    for key in ("base", "allow", "paths"):
        p.add_argument("--" + key, nargs="?", const="")
    for key in ("committed-only", "allow-serial", "json"):
        p.add_argument("--" + key, action="store_true")
    try:
        a = p.parse_args(argv)
        topo = load_fleet_config(a.repo, a.config).get("domain_topology")
        if topo is None:
            if a.enforce or a.summary:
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
            paths = (
                sorted(s.strip() for s in a.paths.split(",") if s.strip())
                if a.paths is not None
                else _changed(a.repo, a.base, a.committed_only, a.enforce)
            )
            if a.enforce:
                errors = enforce_write_scope(topo, paths, allow, a.allow_serial)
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
                result = classify_paths(topo, paths)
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
