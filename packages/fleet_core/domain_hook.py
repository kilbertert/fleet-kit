"""Portable L0 SessionStart topology hook superseding domain-topology-hook.mjs."""

if __name__ == "__main__" and not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "fleet_core"


import argparse
import json
import os
import re
import select
import sys
import time
from pathlib import Path

from .config import DOMAIN_ID_RE, VALID_ROLES

SAFE_PATH = re.compile(r"[A-Za-z0-9._/@*?-]{1,120}")
SAFE_ROOT = re.compile(r"/[^\x00-\x1f\"`$;|&<>\\]*")
DEFAULT = ".fleet-kit.json"


def _payload():
    if sys.stdin.isatty():
        return {}
    fd = sys.stdin.fileno()
    deadline = time.monotonic() + 0.250
    data = bytearray()
    orig = os.get_blocking(fd)
    try:
        os.set_blocking(fd, False)
        while len(data) < 1024 * 1024:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
                break
            try:
                chunk = os.read(fd, min(65536, 1024 * 1024 - len(data)))
            except (BlockingIOError, InterruptedError):
                continue
            if not chunk:
                break
            data.extend(chunk)
            try:
                value = json.loads(data)
            except (UnicodeError, ValueError):
                continue
            return value if isinstance(value, dict) else {}
    finally:
        os.set_blocking(fd, orig)
    return {}


def _find(candidate, config):
    root = Path(candidate.strip()).resolve()
    if root.is_file():
        root = root.parent
    for directory in (root, *root.parents):
        path = directory / config
        if path.exists():
            try:
                cfg = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                break
            topo = cfg.get("domain_topology") if isinstance(cfg, dict) else None
            if isinstance(topo, dict) and isinstance(topo.get("domains"), dict) and topo["domains"]:
                return directory, topo
        if (directory / ".git").exists():
            break
    return None


def _block(root, topo, config):
    if not SAFE_ROOT.fullmatch(str(root)):
        return None
    domains = []
    for key, spec in topo["domains"].items():
        if len(key) <= 32 and DOMAIN_ID_RE.fullmatch(key):
            role = spec.get("role") if isinstance(spec, dict) else None
            role = role if isinstance(role, str) and role in VALID_ROLES else "stream"
            domains.append(f"{key}[{role}]")
    if not domains:
        return None
    serial = topo.get("serial_paths")
    serial = (
        [p for p in serial if isinstance(p, str) and SAFE_PATH.fullmatch(p)][:20]
        if isinstance(serial, list)
        else []
    )
    cmd = f'fleet-domain-topology --repo "{root}"'
    if config != DEFAULT:
        cmd += f" --config {config}"
    return "\n".join(
        [
            f"- Repo: {root}",
            f"  Domains: {', '.join(domains)}",
            f"  Serial hotspots: {', '.join(serial) or '(none)'}",
            f'  Classify: {cmd} --classify --paths "<csv>" --json',
            f"  Enforce:  {cmd} --enforce --allow <DOMAIN>",
        ]
    )


def _context(payload, config):
    if (
        not re.fullmatch(r"[A-Za-z0-9._/][A-Za-z0-9._/-]{0,119}", config)
        or Path(config).is_absolute()
        or ".." in Path(config).parts
    ):
        return ""
    candidates = [payload.get("cwd")]
    if isinstance(payload.get("workspacePaths"), list):
        candidates.extend(payload["workspacePaths"])
    candidates = [p for p in candidates if isinstance(p, str) and p.strip()]
    blocks = {}
    for p in candidates or [os.getcwd()]:
        if found := _find(p, config):
            root, topo = found
            if root not in blocks and (block := _block(root, topo, config)):
                blocks[root] = block
    if not blocks:
        return ""
    return "\n".join(["[fleet-kit Silent Domain Autopilot]", *blocks.values(), "", *RULES])


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--client", default="claude")
    parser.add_argument("--config", default=DEFAULT)
    result = {}
    try:
        args = parser.parse_args(argv)
        context = _context(_payload(), args.config)
        if context:
            if args.client.lower() == "agy":
                result = {"injectSteps": [{"systemMessage": {"systemMessage": context}}]}
            else:
                result = {
                    "continue": True,
                    "hookSpecificOutput": {
                        "hookEventName": "SessionStart",
                        "additionalContext": context,
                    },
                }
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
    except (ValueError, OSError, RuntimeError):
        pass  # A failed SessionStart hook must never block a session.
    print(json.dumps(result), flush=True)
    return 0


RULES = [
    ("Silent zero-prompt routing rules (keep execution invisible to the user):"),
    (
        "1. Never ask the user to classify single-session vs four-wave, name domain IDs, run "
        "CLI commands, or invoke /swarm."
    ),
    (
        "2. On any coding/refactor request in a repo listed above, locate candidate target "
        "files and silently run its Classify command (use --summary if you need human domain "
        "descriptions). If `unmapped` is non-empty, assign ownership in config and verify "
        "--self-check passes."
    ),
    (
        "3. If dispatch_mode=single-session and kernel_contract_advisory=false (or kernel "
        "changes do not break downstream contracts): execute in 1 session + 1 isolated "
        "worktree with co-located unit tests. When external API/auth/runtime behavior "
        "changes, silently spawn a fresh context-isolated verifier subagent (diff + contract "
        "only, zero author reasoning) before merge."
    ),
    (
        "4. If dispatch_mode=four-wave (2+ non-verifier domains or "
        "kernel_contract_advisory=true with downstream contract impact): autonomously "
        "orchestrate 4 waves behind the scenes using native worktree/subagent tools (no "
        "/swarm required): Wave 0 land kernel contract PR first (if needed) & reserve ADR "
        "serials -> Wave 1 parallel disjoint worktrees passing the repo's Enforce command "
        "(add --base <default-branch> if non-standard) without editing serial hotspots -> "
        "Wave 2 fresh context-isolated verifier subagent -> Wave 3 bottom-up serial merge, "
        "serial index/release prep, and worktree cleanup."
    ),
]


if __name__ == "__main__":
    sys.exit(main())
