"""Plan CI tiers, balance horizontal test shards, and verify JUnit evidence."""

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
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

from .config import FleetConfigError, glob_to_regexp, load_fleet_config, normalize_posix, repo_path
from .domain_topology import _git

IGNORED = {".git", "node_modules", "__pycache__", ".venv", ".pytest_cache", ".mypy_cache"}
IGNORED.update(
    "target dist build .output unpackage uni_modules coverage playwright-report "
    "test-results .gradle .next .nuxt vendor".split()
)


def load_config(repo, config_rel=".fleet-kit.json", required=False):
    raw = load_fleet_config(repo, config_rel, required=required).get("ci_gate")
    if raw is None:
        if required:
            raise FleetConfigError(f"ci_gate section missing in {config_rel}")
        return None
    return settings(raw)


def settings(raw):
    sh = raw.get("sharding") or {}
    gate = raw.get("junit_gate") or {}
    return {
        "docs_globs": raw.get("docs_globs") or [],
        "docs_test_pattern": raw.get("docs_test_pattern") or "",
        "routes": raw.get("routes") or {},
        "shards": int(sh.get("shards") or 1),
        "roots": ["tests"] if sh.get("test_roots") is None else sh["test_roots"],
        "include": sh.get("include") or "test_*.py",
        "exclude": sh.get("exclude", []),
        "mode": sh.get("mode", "file-shards"),
        "probe": raw.get("docs_reader_probe_regex"),
        "weights": {normalize_posix(k): v for k, v in (sh.get("weights") or {}).items()},
        "full_floor": int(gate.get("full_floor") or 0),
        "docs_floor": int(gate.get("docs_floor") or 0),
        "max_skipped": 10 if gate.get("max_skipped") is None else int(gate["max_skipped"]),
    }


def schema_summary(cfg):
    return (
        f"shards={cfg['shards']}, routes={len(cfg['routes'])}, "
        f"full_floor={cfg['full_floor']}, docs_floor={cfg['docs_floor']}"
    )


def self_check(repo, cfg):
    for path in cfg["weights"]:
        if not repo_path(repo, path).is_file():
            raise FleetConfigError(f"missing sharding.weights file: {path}")
    if cfg["probe"]:
        rx = re.compile(cfg["probe"])
        selected = set(collect_files(repo, cfg, docs=True))
        for path in sorted(set(collect_files(repo, cfg)) - selected):
            if rx.search((repo / path).read_text(encoding="utf8", errors="replace")):
                raise FleetConfigError(f"docs test selection misses reader: {path}")


def visible_files(root, *, include_untracked=True):
    """Use the Git inventory, never hiding tracked files behind build-dir heuristics."""
    root = Path(root).resolve()
    if not root.is_dir():
        raise ValueError(f"missing directory: {root}")
    if (_git(root, "rev-parse", "--is-inside-work-tree", optional=True) or "").strip() == "true":
        candidates = [name for name in _git(root, "ls-files", "--cached", "-z").split("\0") if name]
        if include_untracked:
            others = _git(root, "ls-files", "--others", "--exclude-standard", "-z").split("\0")
            candidates.extend(
                name for name in others if name and not IGNORED.intersection(Path(name).parts)
            )
        for name in dict.fromkeys(candidates):
            path = root / name
            if not path.is_symlink() and path.is_file() and path.resolve() == path:
                yield path
        return
    for directory, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d not in IGNORED]
        for name in names:
            path = Path(directory, name)
            if not path.is_symlink() and path.is_file():
                yield path


def collect_files(repo, cfg, docs=False, *, include_untracked=True):
    repo = Path(repo).resolve()

    def matcher(globs):
        if isinstance(globs, str):
            globs = [globs]
        rules = [(glob_to_regexp(g), "/" in g) for g in globs]
        return lambda rel: any(rx.fullmatch(rel if full else Path(rel).name) for rx, full in rules)

    include = matcher(cfg["include"])
    exclude = matcher(cfg.get("exclude", []))
    files = set()
    for name in cfg["roots"]:
        root = (repo / normalize_posix(name)).resolve()
        root.relative_to(repo)
        if root.is_file():
            files.add(root.relative_to(repo).as_posix())
            continue
        if root.is_dir():
            for path in visible_files(root, include_untracked=include_untracked):
                rel = path.relative_to(repo).as_posix()
                if include(rel):
                    files.add(rel)
    files = {f for f in files if not exclude(f)}
    if docs and cfg["docs_test_pattern"]:
        rx = re.compile(cfg["docs_test_pattern"])
        files = {
            f for f in files if rx.search((repo / f).read_text(encoding="utf-8", errors="replace"))
        }
    if any("\n" in f or "\r" in f for f in files):
        raise ValueError("newline in test path cannot be encoded in shard file list")
    return sorted(files)


def _changed(repo, base, head):
    base, head = (base or "").strip(), (head or "").strip()
    if any(not ref or not ref.strip("0") or ref.startswith("-") for ref in (base, head)):
        return [], "missing_refs"

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "core.quotepath=off", *args], cwd=repo, stderr=subprocess.DEVNULL
        )

    try:
        if git("rev-parse", "--is-shallow-repository").strip() != b"false":
            return [], "unresolvable_merge_base"
        merge_base = git("merge-base", base, head).decode().strip()
    except subprocess.CalledProcessError:
        return [], "unresolvable_merge_base"
    try:
        diff = git("diff", "--name-only", "--no-renames", "-z", merge_base, head, "--")
    except subprocess.CalledProcessError:
        return [], "git_diff_failed"
    return [os.fsdecode(f) for f in diff.split(b"\0") if f], "empty_diff"


def plan_ci(repo, cfg, base="", head="", paths=None):
    if paths is None:
        changed, reason = _changed(repo, base, head)
    else:
        changed = [normalize_posix(f.strip()) for f in re.split("[,\r\n]", paths) if f.strip()]
        reason = "empty_diff"
    routes = dict.fromkeys(cfg["routes"], True)
    tier = "full"
    warning = ""
    if changed:
        docs = [glob_to_regexp(g) for g in cfg["docs_globs"]]
        docs_only = all(any(rx.fullmatch(f) for rx in docs) for f in changed)
        if docs_only and cfg["docs_test_pattern"] and not collect_files(repo, cfg, docs=True):
            reason = "empty_docs_test_selection"
            warning = "docs_test_pattern matched 0 files; using full tier"
        else:
            tier, reason = (
                ("docs", "docs_only") if docs_only else ("full", "code_or_config_changed")
            )
            for key, globs in cfg["routes"].items():
                patterns = [glob_to_regexp(g) for g in globs]
                routes[key] = any(rx.fullmatch(f) for rx in patterns for f in changed)
    elif reason in {"unresolvable_merge_base", "git_diff_failed"}:
        warning = "git change set unavailable; using full tier"
    mode = cfg.get("mode", "file-shards")
    build = mode == "build-only"
    n = 0 if build else 1 if tier == "docs" else cfg["shards"]
    return dict(
        tier=tier,
        floor=cfg[tier + "_floor"],
        max_skipped=cfg["max_skipped"],
        total_shards=n,
        mode=mode,
        run_tests=not build or tier == "full",
        shards=0 if build else list(range(1, n + 1)),
        routes=routes,
        changed=changed,
        reason=reason,
        warning=warning,
    )


def partition_shards(repo, cfg, k, n, tier="full"):
    if not 1 <= k <= n:
        raise ValueError("expected 1 <= shard <= total")
    if cfg.get("mode") == "build-only":
        return dict(files=[], load=0, bucketLoads=[0] * n, totalFiles=0, warning="")
    files = collect_files(repo, cfg, docs=tier == "docs")
    warning = ""
    if not files and tier == "docs":
        warning = "empty documentation selection; using full test list"
        files = collect_files(repo, cfg)
    if not files:
        raise ValueError("0 test files discovered")

    def weight(path):
        if path in cfg["weights"]:
            return cfg["weights"][path]
        return max(1, ((repo / path).stat().st_size + 4095) // 4096)

    weighted = sorted((-weight(f), f) for f in files)
    loads = [0] * n
    selected = []
    for neg_weight, path in weighted:
        bucket = min(range(n), key=loads.__getitem__)
        loads[bucket] -= neg_weight
        if bucket == k - 1:
            selected.append(path)
    return dict(
        files=sorted(selected),
        load=loads[k - 1],
        bucketLoads=loads,
        totalFiles=len(files),
        warning=warning,
    )


class _NoDTD(ET.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise ValueError("DOCTYPE and ENTITY declarations forbidden")


def parse_junit_xml(data):
    root = ET.fromstring(data, parser=ET.XMLParser(target=_NoDTD()))
    if root.tag not in {"testsuite", "testsuites"}:
        raise ValueError("expected testsuite or testsuites root")
    counts = Counter()
    outcome_tags = ("error", "failure", "skipped")
    case_outcomes = {}
    owned_nodes = set()
    for case in root.iter("testcase"):
        tags = set()
        for node in case.iter():
            if node is not case:
                tags.add(node.tag)
                if node.tag in outcome_tags:
                    owned_nodes.add(node)
        status = (case.attrib.get("status") or "").strip().lower()
        if status in ("skipped", "disabled", "ignored"):
            tags.add("skipped")
        case_outcomes[case] = tags
        if "testcase" in tags:
            raise ValueError("nested testcase")
        key = next((k for k in outcome_tags if k in tags), "passed")
        counts[key] += 1
    for node in root.iter():
        if node.tag in outcome_tags and node not in owned_nodes:
            raise ValueError(f"{node.tag} outside testcase")
    for suite in root.iter():
        if suite.tag not in {"testsuite", "testsuites"}:
            continue
        actual = sum(1 for _ in suite.iter("testcase"))
        suite_errors = sum("error" in case_outcomes[c] for c in suite.iter("testcase"))
        if "tests" in suite.attrib:
            reported_tests = int(suite.attrib["tests"])
            if (
                reported_tests < 0
                or reported_tests > actual
                or (suite_errors == 0 and reported_tests != actual)
            ):
                raise ValueError("tests counter conflicts with testcase evidence")
        for attr, tag in (("failures", "failure"), ("errors", "error"), ("skipped", "skipped")):
            if attr in suite.attrib:
                reported = int(suite.attrib[attr])
                if reported < 0 or reported > sum(
                    tag in case_outcomes[c] for c in suite.iter("testcase")
                ):
                    raise ValueError(f"{attr} counter conflicts with testcase evidence")
    return counts


def verify_junit_reports(
    paths, tier, floor, max_skipped, upstream_ok=True, expected_reports=1, summary_path=None
):
    files = set()
    reasons = []
    for path in map(Path, paths):
        if path.is_dir():
            files.update(f.resolve() for f in path.rglob("*.xml") if f.is_file())
        elif path.is_file() and path.suffix == ".xml":
            files.add(path.resolve())
        else:
            reasons.append(f"missing XML report: {path}")
    counts = Counter()
    rows = []
    for path in sorted(files):
        try:
            report = parse_junit_xml(path.read_bytes())
            counts.update(report)
            cells = [str(report[k]) for k in ("passed", "skipped", "failure", "error")]
        except (ValueError, ET.ParseError, LookupError) as exc:
            reasons.append(f"{path}: {exc}")
            cells = ["—"] * 4
        label = path.name.replace("|", r"\|").replace("\n", " ").replace("\r", " ")
        rows.append("| " + " | ".join([label, *cells]) + " |")
    if not upstream_ok:
        reasons.append("upstream CI job failed (upstream_ok=false)")
    if not files or len(files) < expected_reports:
        reasons.append(f"reports={len(files)} < expected_reports={max(1, expected_reports)}")
    if counts["failure"] or counts["error"]:
        reasons.append("JUnit includes failed or errored tests")
    if counts["passed"] < floor:
        reasons.append(f"passed={counts['passed']} < floor={floor}")
    if counts["skipped"] > max_skipped:
        reasons.append(f"skipped={counts['skipped']} > max_skipped={max_skipped}")
    summary = (
        f"tier={tier} passed={counts['passed']} skipped={counts['skipped']} "
        f"failed={counts['failure']} reports={len(files)} errors={counts['error']} "
        f"floor={floor} max_skipped={max_skipped}"
    )
    message = "\n".join([summary, *reasons])
    print(message, file=sys.stderr if reasons else sys.stdout)
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as stream:
            print("### CI Gate Summary", summary, sep="\n\n", file=stream)
            print(f"\nStatus: {'FAILED' if reasons else 'PASSED'}", file=stream)
            print(
                f"Policy: passed >= {floor}; skipped <= {max_skipped}; failed and errors == 0; "
                f"reports >= {max(1, expected_reports)}; upstream_ok={upstream_ok}",
                file=stream,
            )
            print("\n| Report | Passed | Skipped | Failed | Errors |", file=stream)
            print("| --- | ---: | ---: | ---: | ---: |", *rows, sep="\n", file=stream)
            if reasons:
                print("\nFailure reasons:", *(f"- {r}" for r in reasons), sep="\n", file=stream)
    return not reasons


def _outputs(path, entries, mode="a"):
    if path:
        with open(path, mode, encoding="utf-8") as stream:
            for key, val in entries.items():
                if "\n" in str(val) or "\r" in str(val):
                    raise ValueError("multiline CI output")
                print(f"{key}={val}", file=stream)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    for mode in ("self-check", "plan", "shard-files", "verify-junit"):
        modes.add_argument("--" + mode, action="store_true")
    parser.add_argument("--repo", type=Path, default=os.getenv("FLEET_REPO_ROOT", "."))
    parser.add_argument("--config", default=".fleet-kit.json")
    parser.add_argument("--base", default=os.getenv("PR_BASE", ""))
    parser.add_argument("--head", default=os.getenv("PR_HEAD", ""))
    parser.add_argument("--paths")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--shard", default="")
    parser.add_argument("--format", choices=("paths", "maven-test-filter"), default="paths")
    parser.add_argument("--build-only-ok", action="store_true")
    parser.add_argument("--tier", choices=("full", "docs"), default="full")
    parser.add_argument("--upstream-ok", choices=("true", "false"), default="true")
    for flag in ("floor", "max-skipped", "expected-reports"):
        parser.add_argument("--" + flag)
    parser.add_argument("--summary-path", default=os.getenv("GITHUB_STEP_SUMMARY"))
    for flag in ("github-output", "gitlab-dotenv", "output-file"):
        parser.add_argument("--" + flag, type=Path)
    parser.add_argument("reports", nargs="*")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
    try:
        for flag in ("floor", "max-skipped", "expected-reports"):
            name = flag.replace("-", "_")
            raw = getattr(args, name)
            if raw is not None:
                if not re.fullmatch(r"[0-9]+", raw.strip()):
                    raise ValueError(f"--{flag} must be a non-negative integer")
                setattr(args, name, int(raw))
        repo = args.repo.resolve()
        cfg = load_config(repo, args.config, required=args.plan or args.shard_files)
        if args.self_check:
            if cfg:
                self_check(repo, cfg)
            print(
                f"ci-gate: schema ok ({schema_summary(cfg)})"
                if cfg
                else "ci-gate: no ci_gate section (skipping)"
            )
            return 0
        if args.verify_junit:
            if args.build_only_ok:
                if not cfg or cfg["mode"] != "build-only":
                    raise ValueError("--build-only-ok requires build-only mode")
                if args.upstream_ok != "true":
                    raise ValueError("upstream build failed")
                if (
                    not args.reports
                    and not args.expected_reports
                    and not args.floor
                    and not cfg[args.tier + "_floor"]
                ):
                    print("build-only: upstream ok")
                    return 0
            cfg = cfg or {"full_floor": 0, "docs_floor": 0, "max_skipped": 10}
            values = [
                default if val is None else val
                for val, default in [
                    (args.floor, cfg[args.tier + "_floor"]),
                    (args.max_skipped, cfg["max_skipped"]),
                    (args.expected_reports, 1),
                ]
            ]
            return int(
                not verify_junit_reports(
                    args.reports,
                    args.tier,
                    *values[:2],
                    args.upstream_ok == "true",
                    values[2],
                    args.summary_path,
                )
            )
        if args.plan:
            result = plan_ci(repo, cfg, args.base, args.head, args.paths)
            entries = {k: result[k] for k in ("tier", "floor", "max_skipped", "total_shards")}
            entries.update(mode=result["mode"], run_tests=str(result["run_tests"]).lower())
            for key in ("shards", "routes"):
                value = [] if key == "shards" and result[key] == 0 else result[key]
                entries[key + "_json"] = json.dumps(value, separators=(",", ":"))
            entries.update({"route_" + k: str(v).lower() for k, v in result["routes"].items()})
            _outputs(args.github_output, entries)
            _outputs(args.gitlab_dotenv, entries, mode="w")
        else:
            if not re.fullmatch(r"[0-9]+/[0-9]+", args.shard):
                raise ValueError("--shard must be <index>/<total>")
            result = partition_shards(repo, cfg, *map(int, args.shard.split("/")), tier=args.tier)
            entries = {"count": len(result["files"])}
            listing = "".join(f + "\n" for f in result["files"])
            if args.format == "maven-test-filter" and result["files"]:

                def _maven_name(rel):
                    marker = "src/test/java/"
                    if marker in rel:
                        sub = rel.split(marker, 1)[1]
                        if sub.endswith(".java"):
                            return sub[:-5].replace("/", ".")
                    return Path(rel).stem

                names = [_maven_name(f) for f in result["files"]]
                counts = Counter(_maven_name(f) for f in collect_files(repo, cfg))
                if any(counts[name] > 1 for name in names):
                    raise ValueError("ambiguous Maven test class; split module test roots")
                if any(not re.fullmatch(r"[\w$]+(?:\.[\w$]+)*", name) for name in names):
                    raise ValueError("invalid Maven test class")
                listing = ",".join(names) + "\n"
            if args.output_file:
                args.output_file.parent.mkdir(parents=True, exist_ok=True)
                args.output_file.write_text(listing, encoding="utf-8")
                entries["file_list_path"] = str(args.output_file.resolve())
            elif not args.json:
                print(listing, end="")
            _outputs(args.github_output, entries)
            _outputs(args.gitlab_dotenv, entries, mode="w")
        if result["warning"]:
            print(result["warning"], file=sys.stderr)
        if args.plan or args.json:
            print(json.dumps(result, indent=2))
        return 0
    except (OSError, ValueError) as exc:
        print(f"ci-gate: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
