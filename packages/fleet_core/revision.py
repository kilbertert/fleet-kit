"""Read immutable Git trees for mandatory checks. No checkout or source execution."""

if __name__ == "__main__" and not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "fleet_core"


import io
import re
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path

from .config import FleetConfigError, repo_path


def git(repo, *args, payload=None):
    result = subprocess.run(
        ["git", "--no-replace-objects", "-c", "core.quotePath=false", *args],
        cwd=repo,
        input=payload,
        capture_output=True,
    )
    if result.returncode:
        raise FleetConfigError(f"cannot read Git evidence: {args[0]}")
    return result.stdout


def commit(repo, ref):
    if not (ref == "HEAD" or ref.startswith("refs/remotes/origin/")):
        raise FleetConfigError("expected a protected target ref")
    try:
        revision = (
            git(repo, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}")
            .decode()
            .strip()
        )
    except FleetConfigError as exc:
        raise FleetConfigError("missing target or head commit") from exc
    if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", revision):
        raise FleetConfigError("ambiguous Git revision")
    return revision


def inventory(repo, revision):
    files = {}
    for entry in git(repo, "ls-tree", "-rz", "--full-tree", revision).split(b"\0"):
        if not entry:
            continue
        identity, name = entry.decode().split("\t", 1)
        mode, _, oid = identity.split()
        if name in files or any(c in name for c in "\r\n\t\\"):
            raise FleetConfigError("ambiguous repository path")
        files[name] = (mode, oid)
    return files


@contextmanager
def sources(repo, files):
    """Project only policy and Python blobs, ignoring worktree filters and export rules."""
    selected = {k: v for k, v in files.items() if k.endswith(".py") or k == ".fleet-kit.json"}
    request = b"".join(oid.encode() + b"\n" for _, oid in selected.values())
    stream = io.BytesIO(git(repo, "cat-file", "--batch", payload=request))
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        for k, (mode, oid) in selected.items():
            if mode not in ("100644", "100755"):
                raise FleetConfigError(f"non-file import or config: {k}")
            header = stream.readline().decode().split()
            if len(header) != 3 or header[:2] != [oid, "blob"]:
                raise FleetConfigError("missing Git blob")
            path = repo_path(root, k)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as handle:
                handle.write(stream.read(int(header[2])))
            if stream.read(1) != b"\n":
                raise FleetConfigError("incomplete Git blob")
        yield root
