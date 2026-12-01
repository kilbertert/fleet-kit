"""Read fleet.config/v1 without executing repository-supplied commands."""

import ast
import json
import math
import re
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
    glob_to_regexp(_default(sharding, "include", "test_*.py"))
    for key, weight in _object(_default(sharding, "weights", {}), "weights").items():
        _string(key, "weights key")
        if type(weight) not in (int, float) or not 0 < weight < math.inf:
            raise FleetConfigError(f"weights[{key!r}] must be a finite positive number")
    junit = _object(_default(ci, "junit_gate", {}), "ci_gate.junit_gate")
    for field in ("full_floor", "docs_floor", "max_skipped"):
        value = _default(junit, field, 0)
        if not _integer(value) or value < 0:
            raise FleetConfigError(f"junit_gate.{field} must be a non-negative integer")


def _invalid_constant(token: str) -> None:
    raise ValueError(f"invalid JSON constant {token}")


def load_fleet_config(
    repo_root: Path, config_rel: str = ".fleet-kit.json", *, required: bool = False
) -> dict[str, Any]:
    """Return the validated JSON object unchanged, or {} for an absent optional file."""
    path = repo_root / config_rel
    try:
        raw = json.loads(path.read_text(encoding="utf-8"), parse_constant=_invalid_constant)
    except FileNotFoundError as exc:
        if required:
            raise FleetConfigError(f"config file not found: {config_rel}") from exc
        return {}
    except (OSError, ValueError) as exc:
        raise FleetConfigError(f"cannot read {config_rel}: {exc}") from exc

    config = _object(raw, config_rel)
    if config.get("schema") != "fleet.config/v1":
        raise FleetConfigError('schema must be "fleet.config/v1"')
    for field in ("fleet_kit_ref", "consensus_compatibility"):
        _string(config.get(field), field)
    for section in ("policy_gate", "domain_topology", "ci_gate", "sdlc"):
        if section in config:
            _object(config[section], section)
    policy = config.get("policy_gate", {})
    _boolean(policy, "adr_check")
    _strings(policy.get("custom_checks", []), "policy_gate.custom_checks")
    if "domain_topology" in config:
        _validate_domains(config["domain_topology"])
    if "ci_gate" in config:
        _validate_ci(config["ci_gate"])
    return config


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
                base = resolve_name("." * node.level + (node.module or ""), package)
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
