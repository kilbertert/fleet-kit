"""Gate removed paths cheaply; simulate remote merges only for an explicit report."""

if __name__ == "__main__" and not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "fleet_core"


import argparse
import json
import os
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

from .config import glob_to_regexp, load_fleet_config
from .domain_topology import _git, default_ref
from .workspace_hygiene import check_forbidden_tracked_paths

FIXED = ("removed", "exclusive", "serial", "shared")


def check(repo, surface):
    return check_forbidden_tracked_paths(repo, surface.get("removed", {}))


def report(repo, surface, base):
    tip = _git(repo, "rev-parse", "--verify", "--end-of-options", base + "^{commit}").strip()
    refs = _git(repo, "for-each-ref", "--format=%(refname) %(objectname)", "refs/remotes")
    counts = Counter()
    examined = 0
    unrelated = []
    for row in refs.splitlines():
        ref, sha = row.split()
        if sha == tip or re.search(
            r"/(?:HEAD$|dependabot/|renovate/|bots?/|[^/]*\[bot\]/)", ref, re.I
        ):
            continue
        merge = subprocess.run(
            ["git", "merge-tree", "--write-tree", "--name-only", "--no-messages", "-z", tip, sha],
            cwd=repo,
            capture_output=True,
        )
        if (
            merge.returncode == 128
            and subprocess.run(
                ["git", "merge-base", tip, sha], cwd=repo, capture_output=True
            ).returncode
            == 1
        ):
            unrelated.append(ref)
            continue
        if merge.returncode not in (0, 1) or not merge.stdout:
            raise ValueError(f"cannot simulate merge of {ref}: {os.fsdecode(merge.stderr)}")
        examined += 1
        counts.update(set(os.fsdecode(merge.stdout).split("\0")[1:]) - {""})
    buckets = {k: [] for k in (*FIXED, "source", "hotspot")}
    prose = surface.get("prose_globs", ["**/*.md", "**/*.json", "**/*.feature"])
    locks = surface.get(
        "lockfile_globs", ["**/uv.lock", "**/package-lock.json", "**/pnpm-lock.yaml"]
    )
    for path, count in sorted(counts.items(), key=lambda x: (-x[1], x[0])):
        bucket = next((k for k in FIXED if path in surface.get(k, {})), None)
        if not bucket:
            hot = (
                count >= surface.get("hotspot_threshold", 2)
                and any(glob_to_regexp(g).match(path) for g in prose)
                and not any(glob_to_regexp(g).match(path) for g in locks)
            )
            bucket = "hotspot" if hot else "source"
        buckets[bucket].append(
            dict(
                path=path, branches=count, why=surface.get(bucket, {}).get(path, {}).get("why", "")
            )
        )
    return dict(base=base, examined=examined, buckets=buckets, unrelated=unrelated)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--repo", type=Path, default=Path("."))
    p.add_argument("--config", default=".fleet-kit.json")
    p.add_argument("--base")
    p.add_argument("--json", action="store_true")
    group = p.add_mutually_exclusive_group(required=True)
    for option in ("check", "self-check", "report"):
        group.add_argument("--" + option, action="store_true")
    a = p.parse_args(argv)
    try:
        cfg = load_fleet_config(a.repo, a.config, required=True)
        surface = cfg.get("conflict_surface", {})
        if a.check or a.self_check:
            errors = check(a.repo, surface) if a.check else []
            print(
                json.dumps(dict(ok=not errors, errors=errors))
                if a.json
                else "\n".join(errors) or "conflict-surface ok"
            )
            return int(bool(errors))
        base = a.base or default_ref(a.repo, cfg.get("default_branch")) or "origin/HEAD"
        result = report(a.repo, surface, base)
        if a.json:
            print(json.dumps(result))
        else:
            print(f"{base}: examined {result['examined']} branches")
            for ref in result["unrelated"]:
                print(f"skipped unrelated history: {ref}")
            for key, rows in result["buckets"].items():
                print(f"{key}:")
                for row in rows:
                    print(row["branches"], row["path"], row["why"])
        return 0
    except (OSError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
