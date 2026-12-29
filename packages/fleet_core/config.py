"""Read fleet.config/v1 without executing repository-supplied commands."""

import ast
import json
import keyword
import math
import re
import unicodedata
from collections.abc import Iterable
from importlib.util import resolve_name
from pathlib import Path, PureWindowsPath
from typing import Any

VALID_ROLES = frozenset({"kernel", "stream", "platform", "verifier"})
DOMAIN_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_GLOB_TOKENS = {"**/": "(?:.+/)?", "/**": "(?:/.*)?", "**": ".*", "*": "[^/]*", "?": "[^/]"}


class FleetConfigError(ValueError):
    """The configuration could not be read or does not satisfy fleet.config/v1."""


def normalize_posix(path: str) -> str:
    return path.replace("\\", "/").removeprefix("./")


def glob_to_regexp(pattern: str) -> re.Pattern[str]:
    pattern = _string(pattern, "glob pattern").strip().removeprefix("./")
    tokens = re.findall(r"\*\*/|/\*\*|\*\*|\*|\?|.", pattern, re.DOTALL)
    return re.compile("^" + "".join(_GLOB_TOKENS.get(t, re.escape(t)) for t in tokens) + r"\Z")


def _object(value: Any, field: str) -> dict:
    if not isinstance(value, dict):
        raise FleetConfigError(f"{field} must be an object")
    return value


def _string(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise FleetConfigError(f"{field} must be a non-empty string")
    return value


def _strings(value: Any, field: str, *, nonempty: bool = False) -> list[str]:
    if not isinstance(value, list) or (nonempty and not value):
        raise FleetConfigError(f"{field} must be {'a non-empty' if nonempty else 'an'} array")
    for entry in value:
        _string(entry, field)
    return value


def _globs(value, field, *, nonempty=False):
    for pattern in _strings(value, field, nonempty=nonempty):
        glob_to_regexp(pattern)


def _boolean(section: dict, field: str) -> None:
    if field in section and not isinstance(section[field], bool):
        raise FleetConfigError(f"{field} must be a boolean")


def _default(section: dict, field: str, fallback: Any) -> Any:
    # These optional fields use nullish defaults in fleet-kit.
    value = section.get(field)
    return fallback if value is None else value


def _validate_domains(topo: dict) -> None:
    domains = _object(topo.get("domains"), "domain_topology.domains")
    if not domains:
        raise FleetConfigError("domain_topology.domains must declare at least one domain")
    for key, spec in domains.items():
        if not DOMAIN_ID_RE.fullmatch(key):
            raise FleetConfigError(f"invalid domain id: {key!r}")
        _object(spec, f"domains.{key}")
        if _string(spec.get("role"), f"{key}.role") not in VALID_ROLES:
            raise FleetConfigError(f"invalid role for domain {key}")
        _string(spec.get("summary"), f"{key}.summary")
        _globs(spec.get("globs"), f"{key}.globs", nonempty=True)
        _globs(_default(spec, "exclude", []), f"{key}.exclude")
        _strings(_default(spec, "verify", []), f"{key}.verify")
    for field in ("kernel_domains", "verifier_domains"):
        for key in _strings(topo.get(field, []), field):
            if key not in domains:
                raise FleetConfigError(f"{field} references undeclared domain: {key!r}")
    _globs(_default(topo, "serial_paths", []), "serial_paths")
    _boolean(topo, "require_full_coverage")


def _integer(value: Any) -> bool:
    # JSON numbers such as 1.0 also satisfy Number.isInteger.
    return type(value) is int or isinstance(value, float) and value.is_integer()


def _validate_ci(ci: dict) -> None:
    _globs(_default(ci, "docs_globs", []), "ci_gate.docs_globs")
    pattern = _default(ci, "docs_test_pattern", "")
    if not isinstance(pattern, str):
        raise FleetConfigError("docs_test_pattern must be a string")
    try:
        re.compile(pattern)
    except (re.error, OverflowError) as exc:
        raise FleetConfigError(f"invalid docs_test_pattern: {exc}") from exc
    for key, globs in _object(_default(ci, "routes", {}), "ci_gate.routes").items():
        if not re.fullmatch("[a-z][a-z0-9_]*", key):
            raise FleetConfigError(f"invalid route key: {key!r}")
        _globs(globs, f"routes.{key}", nonempty=True)

    sharding = _object(_default(ci, "sharding", {}), "ci_gate.sharding")
    shards = _default(sharding, "shards", 1)
    if not _integer(shards) or not 1 <= shards <= 16:
        raise FleetConfigError("shards must be an integer between 1 and 16")
    roots = _strings(_default(sharding, "test_roots", ["tests"]), "test_roots", nonempty=True)
    for root in roots:
        cleaned = normalize_posix(root.strip())
        while cleaned.startswith("./"):
            cleaned = cleaned[2:]
        path = PureWindowsPath(cleaned)
        if path.anchor or path.drive or ".." in path.parts:
            raise FleetConfigError(f"test_roots entry must be repository-relative: {root!r}")
    include = _default(sharding, "include", "test_*.py")
    _globs([include] if isinstance(include, str) else include, "include", nonempty=True)
    _globs(sharding.get("exclude", []), "exclude")
    if sharding.get("mode", "file-shards") not in ("file-shards", "build-only"):
        raise FleetConfigError("invalid sharding.mode")
    if "docs_reader_probe_regex" in ci:
        _regex(ci["docs_reader_probe_regex"], "docs_reader_probe_regex")
    for key, weight in _object(_default(sharding, "weights", {}), "weights").items():
        _string(key, "weights key")
        if type(weight) not in (int, float) or not 0 < weight < math.inf:
            raise FleetConfigError(f"weights[{key!r}] must be a finite positive number")
    junit = _object(_default(ci, "junit_gate", {}), "ci_gate.junit_gate")
    for field in ("full_floor", "docs_floor", "max_skipped"):
        value = _default(junit, field, 0)
        if not _integer(value) or value < 0:
            raise FleetConfigError(f"junit_gate.{field} must be a non-negative integer")


def _regex(value, field):
    try:
        re.compile(_string(value, field))
    except (re.error, OverflowError) as exc:
        raise FleetConfigError(f"invalid {field}: {exc}") from exc


def _validate_optional(config, policy):
    if "default_branch" in config:
        _string(config["default_branch"], "default_branch")
    _strings(policy.get("forbidden_tracked_paths", []), "forbidden_tracked_paths")
    _boolean(policy, "lessons_check")
    _boolean(policy, "adr_require_decision_skeleton")
    if policy.get("workspace_skills") not in ("auto", "required"):
        _boolean(policy, "workspace_skills")
    ledger = _object(policy.get("commit_ledger", {}), "commit_ledger")
    if ledger.get("mode", "off") not in ("off", "tagged", "required"):
        raise FleetConfigError("invalid commit_ledger.mode")
    _string(ledger.get("ticket_field", "Ticket"), "ticket_field")
    _strings(ledger.get("required_fields", []), "required_fields")
    for pattern in _strings(ledger.get("ticket_patterns", []), "ticket_patterns"):
        _regex(pattern, "ticket_patterns")
    for key in ("single_ticket_per_commit", "exempt_merge_commits"):
        _boolean(ledger, key)
    surface = _object(config.get("conflict_surface", {}), "conflict_surface")
    threshold = surface.get("hotspot_threshold", 2)
    if type(threshold) is not int or threshold < 2:
        raise FleetConfigError("hotspot_threshold must be an integer >= 2")
    for key in ("prose_globs", "lockfile_globs"):
        _globs(surface.get(key, []), key)
    seen = set()
    for key in ("removed", "exclusive", "serial", "shared"):
        for path, entry in _object(surface.get(key, {}), key).items():
            _string(path, key)
            if path in seen:
                raise FleetConfigError(f"conflict_surface duplicate path: {path}")
            seen.add(path)
            _string(_object(entry, path).get("why"), f"{path}.why")
    arch = _object(config.get("architecture", {}), "architecture")
    sections = {
        "python_imports": ["src_roots"],
        "layout": ["forbidden_prefixes"],
        "docs": ["files", "retired"],
        "tombstones": [
            "absent_paths",
            "retired_python_modules",
            "forbidden_env_prefixes",
            "src_roots",
        ],
        "version_sync": ["python_init_files"],
    }
    if unknown := arch.keys() - sections.keys():
        raise FleetConfigError(f"unknown architecture checks: {sorted(unknown)}")
    for name, fields in sections.items():
        spec = _object(arch.get(name, {}), name)
        for field in fields:
            if field in spec:
                _strings(spec[field], field, nonempty=field in ("files", "src_roots"))
    layout = arch.get("layout", {})
    docs = arch.get("docs", {})
    _boolean(docs, "relative_links")
    areas = docs.get("package_area_links", [])
    _strings([areas] if isinstance(areas, str) else areas, "package_area_links")
    refs = docs.get("backtick_file_refs", False)
    if not isinstance(refs, bool):
        _strings(_object(refs, "backtick_file_refs").get("retired", []), "retired")
    _boolean(layout, "include_untracked")
    for key, rule in _object(layout.get("directories", {}), "directories").items():
        if PureWindowsPath(key).anchor or ".." in PureWindowsPath(key).parts:
            raise FleetConfigError(f"invalid layout directory: {key}")
        for field in ("allow_dirs", "allow_files", "allow_file_globs"):
            _strings(_object(rule, key).get(field, []), field)
    imports = arch.get("python_imports", {})
    _boolean(imports, "acyclic")
    if "debt_baseline" in imports and (
        not imports.get("acyclic", True)
        or not config.get("default_branch")
        or imports["debt_baseline"] != "refs/remotes/origin/" + config["default_branch"]
    ):
        raise FleetConfigError("debt_baseline must be the configured protected remote default")

    for group in ("rules", "facades"):
        entries = imports.get(group, [])
        if not isinstance(entries, list):
            raise FleetConfigError(f"{group} must be an array")
        for entry in entries:
            _object(entry, group)
            if entry.get("scope", "all") not in ("all", "top_level"):
                raise FleetConfigError("invalid import scope")
            if group == "rules":
                if "forbid" not in entry and "allow_only_internal" not in entry:
                    raise FleetConfigError("empty import rule")
                src_from = entry.get("from", entry.get("module"))
                if isinstance(src_from, list):
                    _strings(src_from, "from", nonempty=True)
                else:
                    _string(src_from, "from")
                for key in ("forbid", "allow_only_internal"):
                    _strings(entry.get(key, []), key)
            else:
                _string(entry.get("package"), "package")
                _strings(entry.get("public_entrypoints"), "public_entrypoints", nonempty=True)
    dead = arch.get("tombstones", {})
    project = _object(dead.get("pyproject", {}), "pyproject")
    _string(project.get("path", "pyproject.toml"), "path")
    for key in ("forbidden_scripts", "forbidden_dependency_substrings"):
        _strings(project.get(key, []), key)
    version = arch.get("version_sync", {})
    for key in ("version_file", "pyproject", "package_json", "uv_lock", "release_notes"):
        if key in version:
            _string(version[key], key)


def repo_path(repo, name):
    """Only accept paths inside the checkout, never metadata or linked destinations."""
    root = Path(repo).resolve()
    path = root
    if (
        PureWindowsPath(name).anchor
        or ".." in PureWindowsPath(name).parts
        or ".git" in PureWindowsPath(name).parts
    ):
        raise FleetConfigError(f"unsafe repository path: {name}")
    for part in Path(name).parts:
        path /= part
        if path.is_symlink():
            raise FleetConfigError(f"linked repository path: {name}")
    return path


def _invalid_constant(token: str) -> None:
    raise ValueError(f"invalid JSON constant {token}")


def load_fleet_config(
    repo_root: Path, config_rel: str = ".fleet-kit.json", *, required: bool = False
) -> dict[str, Any]:
    """Return the validated JSON object unchanged, or {} for an absent optional file."""
    path = repo_root / config_rel
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        if required:
            raise FleetConfigError(f"config file not found: {config_rel}") from exc
        return {}
    except (OSError, ValueError) as exc:
        raise FleetConfigError(f"cannot read {config_rel}: {exc}") from exc

    return parse_fleet_config(text, source=config_rel)


def _unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise FleetConfigError("duplicate configuration key")
        result[key] = value
    return result


def parse_fleet_config(text: str, *, source: str = ".fleet-kit.json") -> dict[str, Any]:
    """Validate the same bytes locally and in read-only remote inventory."""
    try:
        raw = json.loads(text, parse_constant=_invalid_constant, object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError) as exc:
        raise FleetConfigError(f"cannot read {source}: {exc}") from exc
    config = _object(raw, source)
    if config.get("schema") != "fleet.config/v1":
        raise FleetConfigError('schema must be "fleet.config/v1"')
    for field in ("fleet_kit_ref", "consensus_compatibility"):
        _string(config.get(field), field)
    for section in ("policy_gate", "domain_topology", "ci_gate", "sdlc"):
        if section in config:
            _object(config[section], section)
    policy = config.get("policy_gate", {})
    _validate_optional(config, policy)
    _boolean(policy, "adr_check")
    _strings(policy.get("custom_checks", []), "policy_gate.custom_checks")
    if "domain_topology" in config:
        _validate_domains(config["domain_topology"])
    if "ci_gate" in config:
        _validate_ci(config["ci_gate"])
    return config


PROFILES = ("five-strict", "five-ratchet")


def _module_names(imports):
    for rule in imports["rules"]:
        if ("from" in rule) == ("module" in rule):
            raise FleetConfigError("use exactly one module source field")
        origin = rule.get("from", rule.get("module"))
        yield from origin if isinstance(origin, list) else [origin]
        yield from rule.get("allow_only_internal", ())
        yield from rule.get("forbid", ())
    for facade in imports["facades"]:
        yield facade["package"]
        yield from facade["public_entrypoints"]


def _require_import_policy(imports, profile):
    if not imports.get("src_roots") or imports.get("acyclic") is not True:
        raise FleetConfigError("explicit Python roots and cycle checks are required")
    if ("debt_baseline" in imports) != (profile == "five-ratchet"):
        raise FleetConfigError("debt policy disagrees with selected profile")
    rules = imports.get("rules", [])
    facades = imports.get("facades", [])
    if not rules or not facades or any(r.get("scope", "all") != "all" for r in rules + facades):
        raise FleetConfigError("all-scope import rules and public interfaces are required")
    if any(not r.get("forbid") and "allow_only_internal" not in r for r in rules):
        raise FleetConfigError("empty dependency restriction")
    # The parser normalizes identifiers, whereas the graph keys are literal.
    for name in _module_names(imports):
        if not unicodedata.is_normalized("NFKC", name) or any(
            not part.isidentifier() or keyword.iskeyword(part) for part in name.split(".")
        ):
            raise FleetConfigError("invalid dotted module name")


def require_profile(config: dict[str, Any], *, target: str, profile: str) -> None:
    """Check a parsed declaration against a profile chosen outside the proposed tree."""
    if profile not in PROFILES or not target or config.get("default_branch") != target:
        raise FleetConfigError("unknown profile or wrong target")
    topo = config.get("domain_topology", {})
    domains = topo.get("domains", {})
    roles = sorted(d["role"] for d in domains.values())
    if roles != ["kernel", "platform", "stream", "stream", "verifier"]:
        raise FleetConfigError("expected five domains: kernel, two streams, platform and verifier")
    for role in ("kernel", "verifier"):
        actual = [key for key, domain in domains.items() if domain["role"] == role]
        if topo.get(role + "_domains") != actual:
            raise FleetConfigError(f"explicit {role} membership disagrees with domain roles")
    if not topo.get("require_full_coverage") or not topo.get("serial_paths"):
        raise FleetConfigError("full ownership and serial paths are required")
    if any(not domain.get("verify") for domain in domains.values()):
        raise FleetConfigError("every domain needs a verification command")
    _require_import_policy(config.get("architecture", {}).get("python_imports", {}), profile)


def scan_python_forbidden_imports(
    py_files: Iterable[Path], forbidden_roots: Iterable[str]
) -> list[str]:
    """Find static imports of a forbidden module or its descendants in Python packages."""
    roots = set(forbidden_roots)
    findings = []
    for path in sorted(py_files):
        source = path.absolute()
        package = ""
        for parent in source.parents:
            if (parent / "__init__.py").is_file():
                # Include nested namespace directories that have no initializer.
                package = ".".join(source.parent.relative_to(parent.parent).parts)
        for node in ast.walk(ast.parse(path.read_bytes(), filename=str(path))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                eff_package = package
                if not eff_package and node.level > 0:
                    ancestors = source.parent.parents
                    base_parent = ancestors[min(node.level, len(ancestors) - 1)]
                    eff_package = ".".join(source.parent.relative_to(base_parent).parts)
                base = resolve_name("." * node.level + (node.module or ""), eff_package)
                names = [base, *(f"{base}.{alias.name}" for alias in node.names)]
            else:
                continue
            for name in names:
                if name in roots or any(name.startswith(root + ".") for root in roots):
                    findings.append(f"{path}:{node.lineno}: forbidden import {name}")
                    break
    return findings


def scan_paths_for_forbidden_patterns(
    paths: Iterable[Path], patterns: Iterable[re.Pattern[str]]
) -> list[str]:
    """Return file and line diagnostics for forbidden text in the supplied files."""
    rules = tuple(patterns)
    findings = []
    for path in sorted(paths):
        with path.open(encoding="utf-8", errors="surrogateescape") as stream:
            for line_no, line in enumerate(stream, 1):
                for rule in rules:
                    if rule.search(line):
                        findings.append(f"{path}:{line_no}: forbidden pattern {rule.pattern}")
    return findings
