"""Detect build stacks and create missing governance files without replacing existing work."""

if __name__ == "__main__" and not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "fleet_core"


import argparse
import json
import re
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
DEFAULT_TEST_EXCLUDES = ["**/TestApplication.java", "**/web-patches/**"]
MANIFEST = ".agents/skills.json"
LIFECYCLE = "docs/doc-lifecycle.json"
CONFIG = ".fleet-kit.json"
_MANIFEST_NAMES = frozenset(
    {
        "pyproject.toml",
        "requirements.txt",
        "uv.lock",
        "setup.py",
        "package.json",
        "pom.xml",
        "go.mod",
        "go.work",
        "pages.json",
    }
)
_PLAYWRIGHT_DEP_RE = re.compile(r"(?<![\w-])(?:pytest-)?playwright(?![\w-])", re.I)
_PLAYWRIGHT_IMPORT_RE = re.compile(
    r"(?m)^\s*(?:from\s+playwright(?:\.\w+)*\s+import\b|import\s+playwright\b)"
    r"|(?:importorskip|import_module)\s*\(\s*[\"']playwright(?:\.[\w.]+)?[\"']"
)
_FLEET_GITLAB_RE = re.compile(
    r"ci/templates/|fleet-policy-gate|tp-policy-gate|fleet-ci-gate|fleet-gate-integrity|fleet-kit"
)
_FLEET_GITHUB_RE = re.compile(
    r"fleet-kit|fleet-policy-gate|tp-policy-gate|actions/policy-gate|actions/ci-plan"
)


def _inventory_files(repo):
    is_git = (
        _git(repo, "rev-parse", "--is-inside-work-tree", optional=True) or ""
    ).strip() == "true"
    if is_git:
        tracked = {
            p.relative_to(repo).as_posix()
            for p in ci_gate.visible_files(repo, include_untracked=False)
        }
        if any(Path(f).name in _MANIFEST_NAMES for f in tracked):
            return tracked, False
    return {p.relative_to(repo).as_posix() for p in ci_gate.visible_files(repo)}, True


def _pyproject_dep_strings(meta):
    items = []
    project = meta.get("project") if isinstance(meta.get("project"), dict) else {}
    for dep in project.get("dependencies") or []:
        if isinstance(dep, str):
            items.append(dep)
    for group in (project.get("optional-dependencies") or {}).values():
        if isinstance(group, list):
            items.extend(d for d in group if isinstance(d, str))
    for group in (meta.get("dependency-groups") or {}).values():
        if isinstance(group, list):
            items.extend(d for d in group if isinstance(d, str))
    poetry = (meta.get("tool") or {}).get("poetry") if isinstance(meta.get("tool"), dict) else None
    if isinstance(poetry, dict):
        for key in (poetry.get("dependencies") or {}, poetry.get("dev-dependencies") or {}):
            if isinstance(key, dict):
                items.extend(str(k) for k in key)
        for grp in (poetry.get("group") or {}).values():
            if isinstance(grp, dict) and isinstance(grp.get("dependencies"), dict):
                items.extend(str(k) for k in grp["dependencies"])
    return items


def _has_playwright_import(repo, root, files):
    prefix = "" if root == Path(".") else root.as_posix().rstrip("/") + "/"
    for rel in sorted(files):
        if not rel.endswith(".py") or (prefix and not rel.startswith(prefix)):
            continue
        name = Path(rel).name
        if not (
            name == "conftest.py"
            or name.startswith("test_")
            or name.endswith("_test.py")
            or "/tests/" in f"/{rel}"
            or rel.startswith("tests/")
        ):
            continue
        try:
            text = (repo / rel).read_text(encoding="utf-8-sig", errors="ignore")
        except OSError:
            continue
        if _PLAYWRIGHT_IMPORT_RE.search(text):
            return True
    return False


def _node_manager(repo, root, files, meta, ancestor_managers):
    def has(name):
        return (root / name).as_posix() in files

    pm = str(meta.get("packageManager") or "").lower()
    if has("pnpm-lock.yaml") or has("pnpm-workspace.yaml") or pm.startswith("pnpm@"):
        return "pnpm"
    if has("yarn.lock") or pm.startswith("yarn@"):
        return "yarn"
    if has("package-lock.json") or pm.startswith("npm@"):
        return "npm"
    for parent in root.parents:
        if parent in ancestor_managers:
            return ancestor_managers[parent]
    return "npm"


def _pom_java_version(pom):
    return next(
        (
            value.strip()
            for key in (
                "java.version",
                "maven.compiler.release",
                "maven.compiler.source",
                "maven.compiler.target",
            )
            if (value := pom.findtext("{*}properties/{*}" + key)) and value.strip()
        ),
        None,
    )


def detect(repo):
    repo = Path(repo).resolve()
    projects = []
    files, _ = _inventory_files(repo)
    manifests = set(_MANIFEST_NAMES)
    ancestor_node_managers = {}
    ancestor_maven_command = {}
    ancestor_maven_java = {}

    for root in sorted(
        {Path(f).parent for f in files if Path(f).name in manifests},
        key=lambda p: (len(p.parts), p.as_posix()),
    ):

        def has(name, root=root):
            return (root / name).as_posix() in files

        def add(stack, kind, root=root, **details):
            projects.append(dict(path=root.as_posix(), stack=stack, kind=kind, **details))

        if any(has(f) for f in ("pyproject.toml", "requirements.txt", "uv.lock", "setup.py")):
            uv = has("uv.lock")
            dep_lines = []
            if has("pyproject.toml"):
                meta = tomllib.loads(
                    (repo / root / "pyproject.toml").read_text(encoding="utf-8-sig")
                )
                uv |= "uv" in meta.get("tool", {})
                dep_lines.extend(_pyproject_dep_strings(meta))
            if has("requirements.txt"):
                for line in (
                    (repo / root / "requirements.txt").read_text(encoding="utf-8-sig").splitlines()
                ):
                    clean = line.split("#", 1)[0].strip()
                    if clean:
                        dep_lines.append(clean)
            if has("setup.py"):
                dep_lines.append(
                    (repo / root / "setup.py").read_text(encoding="utf-8-sig", errors="ignore")
                )
            manager = "uv" if uv else "pip"
            has_pw = any(_PLAYWRIGHT_DEP_RE.search(line) for line in dep_lines) or (
                _has_playwright_import(repo, root, files)
            )
            add(
                "python",
                "playwright-pytest" if has_pw else manager,
                manager=manager,
            )
        if has("package.json"):
            meta = json.loads((repo / root / "package.json").read_text(encoding="utf-8-sig"))
            deps = {**(meta.get("dependencies") or {}), **(meta.get("devDependencies") or {})}
            if has("pnpm-workspace.yaml") or "workspaces" in meta:
                kind = "node-monorepo"
            elif (
                any(
                    "uni-app" in d
                    or "vite-plugin-uni" in d
                    or "vue-cli-plugin-uni" in d
                    or d.startswith("@dcloudio/uni-")
                    for d in deps
                )
                or has("pages.json")
                or has("src/pages.json")
            ):
                kind = "uniapp"
            elif "@vue/cli-service" in deps or "2." in str(deps.get("vue", ""))[:3]:
                kind = "vue2-cli"
            elif "vite" in deps and "vue" in deps:
                kind = "vue3-vite-ts"
            else:
                kind = "node-ts"
            manager = _node_manager(repo, root, files, meta, ancestor_node_managers)
            if kind == "node-monorepo" or has("pnpm-lock.yaml") or has("yarn.lock"):
                ancestor_node_managers[root] = manager
            add("node-ts", kind, manager=manager)
        elif has("pages.json") and has("manifest.json"):
            add("node-ts", "uniapp", manager="hbuilderx")
        if has("pom.xml"):
            pom = ET.parse(
                repo / root / "pom.xml", parser=ET.XMLParser(target=ci_gate._NoDTD())
            ).getroot()
            version = _pom_java_version(pom)
            if version is None:
                version = next(
                    (ancestor_maven_java[p] for p in root.parents if p in ancestor_maven_java),
                    None,
                )
            command = (
                "./mvnw"
                if has("mvnw")
                else next(
                    (
                        ancestor_maven_command[p]
                        for p in root.parents
                        if p in ancestor_maven_command
                    ),
                    "mvn",
                )
            )
            is_reactor = (
                pom.find("{*}modules/{*}module") is not None
                or pom.find("{*}profiles/{*}profile/{*}modules/{*}module") is not None
            )
            if has("mvnw"):
                ancestor_maven_command[root] = "./mvnw"
            if version is not None:
                ancestor_maven_java[root] = version
            add(
                "java-maven",
                "reactor" if is_reactor else "single",
                command=command,
                java_version=version,
            )
        if has("go.mod") or has("go.work"):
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
    _, include_untracked = _inventory_files(repo)
    candidates = stacks or list(TESTS)
    per_stack = {}
    for stack in candidates:
        sh_probe = {
            "test_roots": ["."],
            "include": TESTS[stack],
            "exclude": DEFAULT_TEST_EXCLUDES,
            "shards": 1,
        }
        per_stack[stack] = ci_gate.collect_files(
            repo, ci_gate.settings({"sharding": sh_probe}), include_untracked=include_untracked
        )
    active = [s for s, found in per_stack.items() if found]
    if len(candidates) > 1 and active:
        primary = max(active, key=lambda s: (len(per_stack[s]), s == "python"))
        include = list(TESTS[primary])
        files = per_stack[primary]
    elif len(candidates) == 1:
        include = list(TESTS[candidates[0]])
        files = per_stack[candidates[0]]
    else:
        include = [g for s in candidates for g in TESTS[s]]
        files = sorted({f for found in per_stack.values() for f in found})
    sh = {
        "test_roots": ["."],
        "include": include,
        "exclude": list(DEFAULT_TEST_EXCLUDES),
        "shards": 1,
    }
    ci = {"sharding": sh}
    sh["mode"] = "file-shards" if files else "build-only"
    ci["junit_gate"] = {"full_floor": int(bool(files)), "max_skipped": 0}
    return ci, files


def _has_fleet_ci(repo, provider):
    if provider == "gitlab":
        gitlab = repo / ".gitlab-ci.yml"
        if not gitlab.is_file():
            return False
        text = gitlab.read_text(encoding="utf-8-sig", errors="ignore")
        return bool(_FLEET_GITLAB_RE.search(text))
    if provider == "github":
        wf_dir = repo / ".github/workflows"
        if not wf_dir.is_dir():
            return False
        for wf in sorted(wf_dir.iterdir()):
            if wf.is_file() and wf.suffix.lower() in (".yml", ".yaml"):
                text = wf.read_text(encoding="utf-8-sig", errors="ignore")
                if _FLEET_GITHUB_RE.search(text):
                    return True
    return False


def _sidecars(repo, provider, folder):
    if provider == "auto":
        if (repo / ".gitlab-ci.yml").exists():
            if _has_fleet_ci(repo, "gitlab"):
                return {}
            provider = "gitlab"
        elif (repo / ".github/workflows").is_dir():
            if _has_fleet_ci(repo, "github"):
                return {}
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
        and len(_git(repo, "for-each-ref", "--format=%(refname)", "refs/heads").splitlines()) <= 1
    ):
        remote_refs = [
            line.removeprefix("refs/remotes/origin/")
            for line in (
                _git(
                    repo,
                    "for-each-ref",
                    "--format=%(refname)",
                    "refs/remotes/origin",
                    optional=True,
                )
                or ""
            ).splitlines()
            if line and not line.endswith("/HEAD")
        ]
        head_branch = (_git(repo, "symbolic-ref", "--short", "HEAD", optional=True) or "").strip()
        if not remote_refs or remote_refs == [head_branch]:
            branch = head_branch
    if not branch or _git(repo, "check-ref-format", "--branch", branch, optional=True) is None:
        raise ValueError("provide a valid --default-branch")
    topology = _topology()
    domain_topology.check_topology_self(topology, repo)
    ci, files = _ci(repo, detected["stacks"])
    policy = {"adr_check": False, "adr_require_decision_skeleton": True}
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
            rel_dir = directory.relative_to(repo).as_posix()
            if _git(repo, "check-ignore", "-q", rel_dir, optional=True) is not None:
                continue
            if directory.is_symlink():
                raise ValueError(f"linked skill source: {directory.name}")
            if (directory / "SKILL.md").is_file():
                repo_path(repo, (directory / "SKILL.md").relative_to(repo))
                dest = native / directory.name
                if dest.is_symlink() and dest.resolve() == directory:
                    continue
                if dest.is_symlink() or dest.exists():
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
        gap("missing_domain_topology")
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
            elif (repo / MANIFEST).exists() or (repo / ".agents/skills").is_symlink():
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


def _case_exists(path):
    if path.is_symlink() or path.exists():
        return True
    parent = path.parent
    if not parent.is_dir():
        return False
    target = path.name.casefold()
    return any(child.name.casefold() == target for child in parent.iterdir())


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
                    if not _case_exists(path):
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
