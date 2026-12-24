"""Portable L0 SessionStart topology hook superseding domain-topology-hook.mjs."""

if __name__ == "__main__" and not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "fleet_core"


import argparse
import io
import json
import os
import re
import select
import sys
import threading
import time
from pathlib import Path

from .config import DOMAIN_ID_RE, VALID_ROLES

SAFE_PATH = re.compile(r"[A-Za-z0-9._/@*?-]{1,120}")
SAFE_ROOT = re.compile(r"(?:/[^\x00-\x1f\"`$;|&<>\\]*|[A-Za-z]:[\\/][^\x00-\x1f\"`$;|&<>]*)")
DEFAULT = ".fleet-kit.json"
_MAX_PAYLOAD_BYTES = 1024 * 1024
_READ_TIMEOUT_SECONDS = 0.250


def _read_payload_threaded():
    """Bounded daemon-thread stdin reader for Windows pipes (where select/set_blocking fail)."""
    result = {}
    done = threading.Event()
    stream = sys.stdin

    def _worker():
        data = bytearray()
        try:
            try:
                fd = stream.fileno()
            except (AttributeError, OSError, io.UnsupportedOperation, ValueError):
                fd = None
            if fd is not None:
                while len(data) < _MAX_PAYLOAD_BYTES:
                    chunk = os.read(fd, min(65536, _MAX_PAYLOAD_BYTES - len(data)))
                    if not chunk:
                        break
                    data.extend(chunk)
                    try:
                        value = json.loads(data)
                    except (UnicodeError, ValueError):
                        continue
                    if isinstance(value, dict):
                        result.update(value)
                    return
            else:
                raw = stream.read(_MAX_PAYLOAD_BYTES)
                if raw:
                    value = json.loads(raw)
                    if isinstance(value, dict):
                        result.update(value)
        except (OSError, UnicodeError, ValueError):
            pass
        finally:
            done.set()

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    done.wait(_READ_TIMEOUT_SECONDS)
    return result


def _payload():
    if sys.stdin is None or sys.stdin.isatty():
        return {}
    if os.name == "nt":
        return _read_payload_threaded()
    fd = sys.stdin.fileno()
    deadline = time.monotonic() + _READ_TIMEOUT_SECONDS
    data = bytearray()
    orig = os.get_blocking(fd)
    try:
        os.set_blocking(fd, False)
        while len(data) < _MAX_PAYLOAD_BYTES:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
                break
            try:
                chunk = os.read(fd, min(65536, _MAX_PAYLOAD_BYTES - len(data)))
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
    options = f" --config {config}" if config != DEFAULT else ""
    cmd = f'fleet-domain-topology --repo "{root}"{options}'
    worker = f"fleet-domain-topology --repo .{options}"
    return "\n".join(
        [
            f"- Repo: {root}",
            f"  Domains: {', '.join(domains)}",
            f"  Serial hotspots: {', '.join(serial) or '(none)'}",
            f'  Classify: {cmd} --classify --paths "<csv>" --plan-json - --json',
            f"  Worker root, Enforce: {worker} --enforce --allow <DOMAINS> --allow-path <FILE>",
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
        "2. Before dispatch use the domain-dispatch skill. Supply plan JSON on stdin: boolean "
        "high_risk and kernel_contract, plus slices ([] for one outcome; otherwise each has "
        "outcome, acceptance and literal paths). Only independently acceptable work may split. "
        "Do not dispatch from a bare path hint or a failed plan."
    ),
    (
        "3. Use dispatch_mode for author count only. If contract_first, land and verify the "
        "compatible contract, then replan on the new base without the frozen paths. "
        "If v1_required, obtain fresh independent "
        "verification even for a single author."
    ),
    (
        "4. In four-wave mode assign one isolated worktree per disjoint slice. Enforce its "
        "domains AND literal files before acceptance. Coordinator paths and release closeout "
        "stay serial. No user mode selection."
    ),
]


if __name__ == "__main__":
    sys.exit(main())
