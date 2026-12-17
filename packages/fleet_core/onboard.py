"""Detect build stacks and create missing governance files without replacing existing work."""

if __name__ == "__main__" and not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "fleet_core"


import argparse
import json
import sys
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path

from . import ci_gate, domain_topology
from .config import load_fleet_config, repo_path
from .domain_topology import _git
from .workspace_hygiene import check_workspace_skills

TESTS = {
    "python": ["test_*.py", "*_test.py"],
    "java-maven": [
        "**/src/test/java/**/Test*.java",
        "**/src/test/java/**/*Test.java",
        "**/src/test/java/**/*Tests.java",
        "**/src/test/java/**/*IT.java",
    ],
    "node-ts": [
        g + "." + ext
        for ext in ("js", "ts", "jsx", "tsx", "mjs", "cjs")
        for g in ("*.spec", "*.test", "**/__tests__/**/*")
    ],
    "go": ["*_test.go"],
}
MANIFEST = ".agents/skills.json"
LIFECYCLE = "docs/doc-lifecycle.json"
CONFIG = ".fleet-kit.json"


def detect(repo):
    repo = Path(repo).resolve()
    projects = []
    files = {p.relative_to(repo).as_posix() for p in ci_gate.visible_files(repo)}
    manifests = {
        "pyproject.toml",
        "requirements.txt",
        "uv.lock",
        "setup.py",
        "package.json",
        "pom.xml",
        "go.mod",
    }
    for root in sorted({Path(f).parent for f in files if Path(f).name in manifests}):

        def has(name, root=root):
            return (root / name).as_posix() in files

        def add(stack, kind, root=root, **details):
            projects.append(dict(path=root.as_posix(), stack=stack, kind=kind, **details))

        if any(has(f) for f in ("pyproject.toml", "requirements.txt", "uv.lock", "setup.py")):
            uv = has("uv.lock")
            deps = ""
            if has("pyproject.toml"):
                meta = tomllib.loads((repo / root / "pyproject.toml").read_text(encoding="utf-8"))
                uv |= "uv" in meta.get("tool", {})
                deps = str(meta)
            if has("requirements.txt"):
                deps += (repo / root / "requirements.txt").read_text(encoding="utf-8")
            manager = "uv" if uv else "pip"
            add(
                "python",
                "playwright-pytest" if "playwright" in deps.lower() else manager,
                manager=manager,
            )
        if has("package.json"):
            meta = json.loads((repo / root / "package.json").read_bytes())
            deps = {**(meta.get("dependencies") or {}), **(meta.get("devDependencies") or {})}
            if has("pnpm-workspace.yaml") or "workspaces" in meta:
                kind = "node-monorepo"
            elif any("uni-app" in d for d in deps) or has("pages.json") or has("src/pages.json"):
                kind = "uniapp"
            elif "@vue/cli-service" in deps or "2." in str(deps.get("vue", ""))[:3]:
                kind = "vue2-cli"
            elif "vite" in deps and "vue" in deps:
                kind = "vue3-vite-ts"
            else:
                kind = "node-ts"
            manager = (
                "pnpm"
                if has("pnpm-lock.yaml") or has("pnpm-workspace.yaml")
                else ("yarn" if has("yarn.lock") else "npm")
            )
            add("node-ts", kind, manager=manager)
        if has("pom.xml"):
            pom = ET.parse(
                repo / root / "pom.xml", parser=ET.XMLParser(target=ci_gate._NoDTD())
            ).getroot()
            version = next(
                (
                    value
                    for key in (
                        "java.version",
                        "maven.compiler.release",
                        "maven.compiler.source",
                        "maven.compiler.target",
                    )
                    if (value := pom.findtext("{*}properties/{*}" + key))
                ),
                None,
            )
            add(
                "java-maven",
                "reactor" if pom.find("{*}modules/{*}module") is not None else "single",
                command="./mvnw" if has("mvnw") else "mvn",
                java_version=version,
            )
        if has("go.mod"):
            add("go", "go")
    stacks = sorted({p["stack"] for p in projects})
    return dict(stacks=stacks, projects=projects, polyglot=len(stacks) > 1)


def _topology():
    domains = {
        "K": {"role": "kernel", "summary": "Contracts", "globs": [CONFIG, "**/schema/**"]},
        "P": {
            "role": "platform",
            "summary": "Delivery",
            "globs": [".github/**", ".gitlab-ci.yml", "ci/**"],
        },
        "V": {
            "role": "verifier",
            "summary": "Guides and checks",
            "globs": ["docs/**", "tests/**", "AGENTS.md", ".agents/**"],
        },
    }
    owned = []
    for spec in domains.values():
        spec["exclude"] = owned.copy()
        owned += spec["globs"]
    domains["S"] = {"role": "stream", "summary": "Application", "globs": ["**"], "exclude": owned}
    return dict(
        domains=domains,
        kernel_domains=["K"],
        verifier_domains=["V"],
        require_full_coverage=True,
        serial_paths=["VERSION", "uv.lock", "docs/adr-index.md", LIFECYCLE],
    )


def _json(obj):
    return json.dumps(obj, indent=2, ensure_ascii=False) + "\n"


def _ci(repo, stacks):
    include = [g for s in stacks or TESTS for g in TESTS[s]]
    sh = {"test_roots": ["."], "include": include, "shards": 1}
    ci = {"sharding": sh}
    files = ci_gate.collect_files(repo, ci_gate.settings(ci))
    sh["mode"] = "file-shards" if files else "build-only"
    ci["junit_gate"] = {"full_floor": int(bool(files)), "max_skipped": 0}
    return ci, files


def _sidecars(repo, provider, folder):
    if provider == "auto":
        if (repo / ".gitlab-ci.yml").exists():
            provider = "gitlab"
        elif (repo / ".github/workflows").is_dir():
            provider = "github"
        else:
            remote = _git(repo, "remote", "get-url", "origin", optional=True) or ""
            provider = "github" if "github.com" in remote else "gitlab"
    if provider == "none":
        return {}
    if provider == "github":
        text = """name: Fleet policy
on: [pull_request]
permissions:
  contents: read
jobs:
  policy:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@11bd71901bbe5b1630ceea73d27597364c9af683
        with:
          fetch-depth: 0
          persist-credentials: false
      - uses: kilbertert/fleet-kit/actions/policy-gate@v1
"""
    else:
        text = """fleet-policy:
  stage: test
  variables:
    GIT_DEPTH: "0"
  script:
    - fleet-policy-gate --all
"""
    return {(Path(folder) / f"fleet-{provider}.yml").as_posix(): text}


def _plan(repo, profile, branch, sidecars, detected):
    if not branch:
        branch = (
            (_git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD", optional=True) or "")
            .strip()
            .removeprefix("origin/")
        )
    if (
        not branch
        and not _git(repo, "remote").strip()
        and len(_git(repo, "for-each-ref", "--format=%(refname)", "refs/heads").splitlines()) <= 1
    ):
        branch = (_git(repo, "symbolic-ref", "--short", "HEAD", optional=True) or "").strip()
    if not branch or _git(repo, "check-ref-format", "--branch", branch, optional=True) is None:
        raise ValueError("provide a valid --default-branch")
    topology = _topology()
    domain_topology.check_topology_self(topology, repo)
    ci, files = _ci(repo, detected["stacks"])
    policy = {"adr_check": False}
    cfg = dict(
        schema="fleet.config/v1",
        fleet_kit_ref="v1",
        consensus_compatibility=">=1",
        default_branch=branch,
        domain_topology=topology,
        ci_gate=ci,
        policy_gate=policy,
    )
    if profile != "minimal":
        policy.update(workspace_skills="auto", forbidden_tracked_paths=[".sdlc-run", ".cache/sdlc"])
    if profile == "full-aiops":
        cfg["conflict_surface"] = {"exclusive": {"VERSION": {"why": "Release preparation"}}}
        policy.update(
            lessons_check=(repo / "LESSONS.md").is_file(), adr_check=(repo / "docs/adr").is_dir()
        )
    assets = {
        CONFIG: _json(cfg),
        LIFECYCLE: _json({"schema": "fleet.doc_lifecycle/v1"}),
        "docs/adr-index.md": "# Architecture decisions\n",
        "AGENTS.md": "# Repository checks\n\nRun fleet-policy-gate --all before review. "
        "Respect the ownership rules in .fleet-kit.json.\n",
        **sidecars,
    }
    native = repo_path(repo, ".agents/skills")
    legacy = repo_path(repo, ".claude/skills")
    links = {}
    if legacy.is_dir() and not (repo / MANIFEST).exists():
        for directory in legacy.iterdir():
            if directory.is_symlink():
                raise ValueError(f"linked skill source: {directory.name}")
            if (directory / "SKILL.md").is_file():
                repo_path(repo, (directory / "SKILL.md").relative_to(repo))
                dest = native / directory.name
                if dest.is_symlink() and dest.resolve() == directory:
                    continue
                if dest.exists():
                    raise ValueError(f"conflicting skill: {directory.name}")
                links[dest.relative_to(repo).as_posix()] = f"../../.claude/skills/{directory.name}"
    if not links and not (repo / MANIFEST).exists() and not any(native.glob("*/SKILL.md")):
        assets[".agents/skills/fleet-check/SKILL.md"] = (
            "---\nname: fleet-check\ndescription: Check repository ownership before review.\n---\n"
            "Run fleet-domain-topology --self-check. Resolve orphan and overlapping paths "
            "in .fleet-kit.json before submitting changes.\n"
        )
    assets[MANIFEST] = _json({"entries": [{"path": ".agents/skills"}]})
    return assets, files, links


def audit(repo, sidecars):
    gaps = []

    def gap(code, **info):
        gaps.append(dict(code=code, **info))

    cfg = load_fleet_config(repo)
    if not cfg:
        gap("missing_fleet_config")
    if topo := cfg.get("domain_topology"):
        _, _, orphans, overlaps = domain_topology._inventory(
            dict(topo, require_full_coverage=True), repo
        )
        if orphans:
            gap("orphan_files", paths=orphans)
        if overlaps:
            gap("overlapping_domains", paths=overlaps)
    elif cfg:
        gap("orphan_files", paths=list(filter(None, _git(repo, "ls-files", "-z").split("\0"))))
    if not (repo / MANIFEST).is_file():
        gap("missing_skills_manifest")
    if errors := check_workspace_skills(repo):
        try:
            legacy = repo_path(repo, ".claude/skills")
        except ValueError:
            gap("invalid_workspace_skills", errors=errors)
        else:
            if any(legacy.glob("*/SKILL.md")):
                gap("stranded_claude_skills", errors=errors)
            elif (repo / MANIFEST).exists():
                gap("invalid_workspace_skills", errors=errors)
    if not repo_path(repo, LIFECYCLE).is_file():
        gap("missing_doc_lifecycle")
    for name, content in sidecars.items():
        path = repo_path(repo, name)
        if not path.is_file() or path.read_text(encoding="utf-8") != content:
            gap("ci_template_drift", path=name)
    ci = ci_gate.settings(cfg.get("ci_gate", {}))
    if ci["mode"] == "build-only":
        gap(
            "build_only_with_tests"
            if ci_gate.collect_files(repo, ci)
            else "build_only_without_tests"
        )
    return gaps


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("command", choices=("detect", "plan", "apply", "audit"))
    p.add_argument("--repo", type=Path, default=Path("."))
    p.add_argument("--profile", choices=("minimal", "standard", "full-aiops"), default="standard")
    p.add_argument("--ci", choices=("auto", "gitlab", "github", "none"), default="auto")
    p.add_argument("--sidecar-dir", default="ci/fleet")
    p.add_argument("--default-branch")
    p.add_argument("--json", action="store_true")
    a = p.parse_args(argv)
    try:
        repo = a.repo.resolve(strict=True)
        result = detect(repo)
        if a.command != "detect":
            sidecars = _sidecars(repo, a.ci, a.sidecar_dir)
            if a.command == "audit":
                result["gaps"] = audit(repo, sidecars)
            else:
                assets, files, links = _plan(repo, a.profile, a.default_branch, sidecars, result)
                planned = {}
                for name in (*assets, *links):
                    rel = Path(name)
                    path = repo_path(repo, rel.parent) / rel.name
                    if not path.is_symlink() and not path.exists():
                        planned[name] = repo_path(repo, name)
                create = list(planned)
                result.update(
                    mode="CREATE_ONLY",
                    create=create,
                    preserved=sorted(set(assets) - set(create)),
                    test_files=files,
                    config=json.loads(assets[CONFIG]),
                )
                if a.command == "apply":
                    for name in create:
                        path = planned[name]
                        path.parent.mkdir(parents=True, exist_ok=True)
                        if name in links:
                            path.symlink_to(links[name], target_is_directory=True)
                            continue
                        with path.open("x", encoding="utf8") as stream:
                            stream.write(assets[name])
                    result["created"] = create
        print(json.dumps(result, indent=None if a.json else 2))
        return int(bool(result.get("gaps")))
    except (ValueError, RuntimeError, OSError, ET.ParseError, AttributeError, TypeError) as exc:
        print(f"onboard: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
