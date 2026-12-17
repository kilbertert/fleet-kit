"""Check static architecture contracts without importing application code."""

if __name__ == "__main__" and not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "fleet_core"


import argparse
import ast
import json
import re
import sys
import tomllib
from graphlib import CycleError, TopologicalSorter
from importlib.util import resolve_name
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .ci_gate import visible_files as _files
from .config import FleetConfigError, glob_to_regexp, load_fleet_config, repo_path
from .domain_topology import _git
from .prepare_release import sync


def _paths(repo, untracked):
    flags = ["--others", "--exclude-standard"] if untracked else []
    return filter(None, _git(repo, "ls-files", "--cached", *flags, "-z").split("\0"))


def layout(repo, spec):
    errors = []
    for path in _paths(repo, spec.get("include_untracked", False)):
        if any(path.startswith(p) for p in spec.get("forbidden_prefixes", [])):
            errors.append(f"forbidden path: {path}")
        for directory, rule in spec.get("directories", {}).items():
            rel = Path(path)
            if not rel.is_relative_to(directory):
                continue
            if rel == Path(directory):
                errors.append(f"expected directory: {directory}")
                continue
            name, *rest = rel.relative_to(directory).parts
            if rest:
                allowed = name in rule.get("allow_dirs", [])
            else:
                allowed = name in rule.get("allow_files", []) or any(
                    glob_to_regexp(g).match(name) for g in rule.get("allow_file_globs", [])
                )
            if not allowed:
                errors.append(f"unexpected entry under {directory or '.'}: {path}")
    return errors


def _modules(repo, roots):
    modules = {}
    for name in roots:
        root = repo_path(repo, name)
        base = root.parent if (root / "__init__.py").is_file() else root
        for path in _files(root):
            if path.suffix != ".py":
                continue
            module = ".".join(path.relative_to(base).with_suffix("").parts).removesuffix(
                ".__init__"
            )
            if modules.setdefault(module, path) != path:
                raise ValueError(f"ambiguous module {module}")
    return modules


def _imports(path, module):
    tree = ast.parse(path.read_bytes(), filename=str(path))
    package = module if path.name == "__init__.py" else module.rpartition(".")[0]
    pending = [(tree, True)]
    while pending:
        node, top = pending.pop()
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, top, alias.name, None
        elif isinstance(node, ast.ImportFrom):
            base = resolve_name("." * node.level + (node.module or ""), package)
            for alias in node.names:
                yield node.lineno, top, base, alias.name
        else:
            local = isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            pending.extend((child, top and not local) for child in ast.iter_child_nodes(node))


def _under(name, prefix):
    return name == prefix or name.startswith(prefix + ".")


def python_imports(repo, spec):
    repo = Path(repo).resolve()
    modules = _modules(repo, spec.get("src_roots", ["src"]))
    packages = {name[: m.start()] for name in modules for m in re.finditer(r"\.", name)}
    internal = {m.split(".")[0] for m in modules}
    graph = {name: set() for name in modules}
    errors = []
    for module, path in modules.items():
        for line, top, base, alias in _imports(path, module):
            candidate = f"{base}.{alias}"
            target = (
                candidate if alias and (candidate in modules or candidate in packages) else base
            )
            if target in modules and not (
                alias and target == module and path.name == "__init__.py"
            ):
                graph[module].add(target)
            where = f"{path.relative_to(repo)}:{line}: {module} -> {target}"
            for rule in spec.get("rules", []):
                if not top and rule.get("scope") == "top_level":
                    continue
                if not _under(module, rule.get("from", rule.get("module"))):
                    continue
                allow = rule.get("allow_only_internal")
                if any(_under(candidate if alias else base, p) for p in rule.get("forbid", [])) or (
                    allow is not None
                    and target.split(".")[0] in internal
                    and not any(_under(target, p) for p in allow)
                ):
                    errors.append(f"forbidden import: {where}")
            for facade in spec.get("facades", []):
                if not top and facade.get("scope") == "top_level":
                    continue
                pkg = facade["package"]
                public = {
                    p if _under(p, pkg) else f"{pkg}.{p}" for p in facade["public_entrypoints"]
                }
                if not _under(module, pkg) and _under(target, pkg) and target not in public:
                    errors.append(f"private facade import: {where}")
    if spec.get("acyclic", True):
        try:
            TopologicalSorter(graph).prepare()
        except CycleError as exc:
            errors.append("import cycle: " + " -> ".join(reversed(exc.args[1])))
    return errors


def _prose(path):
    lines = []
    fence = None
    for line in path.read_text(encoding="utf8").splitlines():
        if fence:
            if re.fullmatch(r" {0,3}" + fence + r"\s*", line):
                fence = None
        elif start := re.match(r" {0,3}(\x60{3,}(?=[^\x60]*$)|~{3,})", line):
            fence = start[1][0] + "{" + str(len(start[1])) + ",}"
        else:
            lines.append(line)
    return "\n".join(lines)


def _anchors(path):
    seen = set()
    for title in re.findall(r"(?m)^ {0,3}#{1,6}[ \t]+(.+)$", _prose(path)):
        title = re.sub(r"\[([^]]+)\]\([^)]+\)", r"\1", title)
        slug = re.sub(r"[^\w -]", "", title.lower()).strip().replace(" ", "-")
        key = slug
        n = 0
        while key in seen:
            n += 1
            key = f"{slug}-{n}"
        seen.add(key)
    return seen


def docs(repo, spec):
    repo = Path(repo).resolve()
    errors = []
    files = spec.get("files", ["README.md"])
    refs = spec.get("backtick_file_refs", False)
    visible = set(_files(repo)) if refs else set()
    known = {p.name for p in visible}
    retired = refs.get("retired", []) if isinstance(refs, dict) else spec.get("retired", [])
    for name in files:
        doc = repo_path(repo, name)
        source = _prose(doc)
        targets = set()
        prose = re.sub(r"(?s)(?<!\x60)(\x60+)(?!\x60).*?(?<!\x60)\1(?!\x60)", " ", source)
        for dest in re.findall(r"\[[^]]*\]\(\s*<?([^\s)>]+)", prose):
            url = urlsplit(dest)
            if url.scheme or url.netloc:
                continue
            path = (doc.parent / unquote(url.path)).resolve() if url.path else doc
            targets.add(path)
            if spec.get("relative_links", True) and (
                not path.is_relative_to(repo)
                or not path.exists()
                or (
                    url.fragment
                    and path.suffix.lower() in (".md", ".mdx")
                    and (not path.is_file() or unquote(url.fragment) not in _anchors(path))
                )
            ):
                errors.append(f"{name}: broken link {dest}")
        areas = spec.get("package_area_links", [])
        if isinstance(areas, str):
            areas = [areas]
        for folder in areas:
            root = repo_path(repo, folder)
            areas = {
                root / p.relative_to(root).parts[0]
                for p in _files(root)
                if p.suffix == ".py" and p.parent != root
            }
            for area in sorted(areas):
                if area not in targets:
                    errors.append(f"{name}: missing package area link {area.name}")
        if refs:
            for ref in re.findall(r"\x60([\w./-]+\.[\w]+)(?::\d+)?\x60", source):
                p = Path(ref)
                try:
                    missing = (
                        p.name not in known
                        if "/" not in ref
                        else repo_path(repo, ref) not in visible
                    )
                except FleetConfigError:
                    missing = True
                if ref in retired or p.stem in retired or missing:
                    errors.append(f"{name}: invalid file reference {ref}")
    return errors


def tombstones(repo, spec):
    repo = Path(repo).resolve()
    errors = []
    for name in spec.get("absent_paths", []):
        if repo_path(repo, name).exists():
            errors.append(f"retired path exists: {name}")
    retired = spec.get("retired_python_modules", [])
    if retired:
        roots = spec.get("src_roots", ["src"] if (repo / "src").is_dir() else ["."])
        modules = _modules(repo, roots)
        for root in roots:
            for name in retired:
                if repo_path(repo, root).joinpath(*name.split(".")).exists():
                    errors.append(f"retired module exists: {name}")
        for module, path in modules.items():
            if any(_under(module, r) for r in retired):
                errors.append(f"retired module exists: {module}")
            for line, _, base, alias in _imports(path, module):
                if any(_under(base, r) or alias and _under(f"{base}.{alias}", r) for r in retired):
                    errors.append(f"{path}:{line}: retired import {base}")
    if project := spec.get("pyproject"):
        data = tomllib.loads(
            repo_path(repo, project.get("path", "pyproject.toml")).read_text(encoding="utf-8")
        )
        meta = data.get("project", {})
        for script in project.get("forbidden_scripts", []):
            if script in meta.get("scripts", {}):
                errors.append(f"retired script: {script}")
        deps = [
            meta.get("dependencies", []),
            meta.get("optional-dependencies", {}),
            data.get("dependency-groups", {}),
            data.get("build-system", {}).get("requires", []),
        ]
        for needle in project.get("forbidden_dependency_substrings", []):
            if needle.lower() in str(deps).lower():
                errors.append(f"retired dependency: {needle}")
    prefixes = spec.get("forbidden_env_prefixes", [])
    if prefixes:
        for path in _files(repo):
            if path.name == ".fleet-kit.json" or path.suffix in (".md", ".mdx"):
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            for prefix in prefixes:
                if re.search(r"\b" + re.escape(prefix), text):
                    errors.append(f"{path}: retired environment prefix {prefix}")
    return errors


def version_sync(repo, spec):
    sync(repo, spec)
    return []


CHECKS = {f.__name__: f for f in (python_imports, layout, docs, tombstones, version_sync)}


def check(repo, arch, selected="all"):
    errors = []
    if selected != "all" and selected not in arch:
        return [f"missing architecture.{selected}"]
    for name, run in CHECKS.items():
        if name in arch and selected in ("all", name):
            try:
                errors.extend(run(repo.resolve(), arch[name]))
            except (
                ValueError,
                ImportError,
                SyntaxError,
                OSError,
                TypeError,
                KeyError,
                AttributeError,
            ) as exc:
                errors.append(f"{name}: {exc}")
    return errors


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--repo", type=Path, default=Path("."))
    p.add_argument("--config", default=".fleet-kit.json")
    p.add_argument("--json", action="store_true")
    p.add_argument("--check", choices=("all", *CHECKS), default="all")
    a = p.parse_args(argv)
    try:
        cfg = load_fleet_config(a.repo, a.config, required=True)
        errors = check(a.repo, cfg.get("architecture", {}), a.check)
    except (OSError, ValueError) as exc:
        errors = [str(exc)]
    print(
        json.dumps(dict(ok=not errors, errors=errors))
        if a.json
        else "\n".join(errors) or "architecture ok"
    )
    return int(bool(errors))


if __name__ == "__main__":
    sys.exit(main())
