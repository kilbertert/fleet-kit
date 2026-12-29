"""Configuration and static isolation checks for the fleet kernel."""

from .config import (
    DOMAIN_ID_RE,
    PROFILES,
    VALID_ROLES,
    FleetConfigError,
    glob_to_regexp,
    load_fleet_config,
    normalize_posix,
    scan_paths_for_forbidden_patterns,
    scan_python_forbidden_imports,
)

__all__ = [
    "DOMAIN_ID_RE",
    "VALID_ROLES",
    "FleetConfigError",
    "glob_to_regexp",
    "load_fleet_config",
    "normalize_posix",
    "scan_paths_for_forbidden_patterns",
    "scan_python_forbidden_imports",
    "validate_profile_tree",
]


def validate_profile_tree(repo, *, target, head, profile):
    """Verify physical boundaries from committed trees; return the base, not permission."""
    # Keep portable command imports independent of the local preflight entry.
    from . import mr_gate, revision

    if profile not in PROFILES:
        raise FleetConfigError("mandatory checkout requires a known profile")
    base, old, new = mr_gate._committed_inputs(repo, target, head)
    with revision.sources(repo, old) as before, revision.sources(repo, new) as candidate:
        topo, spec = mr_gate._check_policy(candidate, target, profile)
        mr_gate._require_owners(topo, new, profile)
        mr_gate._require_imports(candidate, spec, before, True)
    return base
