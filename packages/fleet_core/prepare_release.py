"""Verify release metadata or atomically replace only the selected version literals."""

if __name__ == "__main__" and not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "fleet_core"


import argparse
import ast
import io
import json
import os
import re
import sys
import tempfile
import tomllib
from pathlib import Path

from .config import load_fleet_config, repo_path

NUMBER = r"(?:0|[1-9][0-9]*)"
IDENT = rf"(?:{NUMBER}|[0-9]*[a-zA-Z-][0-9a-zA-Z-]*)"
SEMVER = re.compile(
    rf"{NUMBER}\.{NUMBER}\.{NUMBER}(?:-{IDENT}(?:\.{IDENT})*)?"
    r"(?:\+[0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*)?"
)
DEFAULTS = {
    "pyproject": "pyproject.toml",
    "package_json": "package.json",
    "uv_lock": "uv.lock",
    "release_notes": "RELEASE-NOTES.md",
}


def _json_version(text):
    data = json.loads(text)
    if not isinstance(data, dict) or not isinstance(data.get("version"), str):
        raise ValueError("missing package version")
    # Skip whole values, so nested dependency versions are never edited.
    decoder = json.JSONDecoder()
    pos = text.index("{") + 1
    spans = []
    while text[pos:].lstrip()[0] != "}":
        pos = re.compile(r"\s*").match(text, pos).end()
        key, pos = decoder.raw_decode(text, pos)
        pos = re.compile(r"\s*:\s*").match(text, pos).end()
        _, end = decoder.raw_decode(text, pos)
        if key == "version":
            spans.append((pos + 1, end - 1))
        pos = re.compile(r"\s*,?\s*").match(text, end).end()
    if len(spans) != 1:
        raise ValueError("ambiguous package version")
    return spans[0]


_TOML_TOKENS = re.compile(
    r'''(?P<multi>"{3}(?:\\.|(?!""").)*?"{3,5}|'{3}.*?'{3,5})'''
    r"""|"(?:\\.|[^"\\])*"|'[^']*'|#[^\n]*""",
    re.S,
)


def _toml_version(text, lock, project):
    data = tomllib.loads(text)
    # Keep source offsets while hiding examples of tables and assignments in prose.
    masked = _TOML_TOKENS.sub(lambda m: " " * len(m[0]) if m["multi"] else m[0], text)
    blocks = list(re.finditer(r"(?m)^[ \t]*\[(.*?)\][ \t]*(?:#.*)?\r?$", masked))
    if lock:
        packages = data.get("package", [])
        names = (
            [
                i
                for i, p in enumerate(packages)
                if re.sub(r"[-_.]+", "-", p.get("name", "").lower())
                == re.sub(r"[-_.]+", "-", project.lower())
            ]
            if project
            else [
                i
                for i, p in enumerate(packages)
                if any(
                    p.get("source", {}).get(k) == "." for k in ("editable", "virtual", "directory")
                )
            ]
        )
        if not names and not project:
            local = [
                i
                for i, p in enumerate(packages)
                if any(
                    isinstance(p.get("source", {}).get(k), str)
                    and not p.get("source", {}).get(k).startswith(("http://", "https://", "git+"))
                    for k in ("editable", "virtual", "directory")
                )
            ]
            if len(local) == 1:
                names = local
        headers = [i for i, m in enumerate(blocks) if re.fullmatch(r"\[\s*package\s*\]", m[1])]
        if len(names) != 1 or len(headers) != len(packages):
            raise ValueError("cannot identify unique project in uv lock")
        index = headers[names[0]]
        expected = packages[names[0]]["version"]
    else:
        headers = [i for i, m in enumerate(blocks) if m[1].strip() == "project"]
        if len(headers) != 1:
            raise ValueError("expected exactly one project table")
        index = headers[0]
        expected = data["project"]["version"]
    end = blocks[index + 1].start() if index + 1 < len(blocks) else len(text)
    found = list(
        re.compile(r"""(?m)^[ \t]*version\s*=\s*["']([^"']+)["']""").finditer(
            masked, blocks[index].end(), end
        )
    )
    if len(found) != 1 or found[0][1] != expected:
        raise ValueError("missing or ambiguous project version")
    return found[0].span(1)


def _python_version(text):
    values = []
    for node in ast.parse(text).body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Name) and t.id == "__version__" for t in targets):
                values.append(node.value)
    if (
        len(values) != 1
        or not isinstance(values[0], ast.Constant)
        or not isinstance(values[0].value, str)
    ):
        raise ValueError("expected one literal __version__")
    node = values[0]
    lines = io.StringIO(text, newline="").readlines()
    segment = ast.get_source_segment(text, node)
    match = re.fullmatch(r"""(?i:[ru]?)("{3}|'{3}|"|')(?P<version>.*?)\1""", segment, re.S)
    if not match or match["version"] != node.value:
        raise ValueError("expected a single unescaped __version__ literal")
    prefix = lines[node.lineno - 1].encode("utf-8")[: node.col_offset].decode("utf-8")
    start = sum(map(len, lines[: node.lineno - 1])) + len(prefix) + match.start("version")
    return start, start + len(node.value)


def _replace(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        temp = Path(tmp.name)
        try:
            tmp.write(data)
            tmp.close()
            temp.chmod(path.stat().st_mode & 0o777)
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def sync(repo, cfg, version=None):
    if cfg is None:
        cfg = {k: v for k, v in DEFAULTS.items() if (repo / v).is_file()}
        cfg["python_init_files"] = [
            p.relative_to(repo).as_posix()
            for p in repo.glob("src/*/__init__.py")
            if not p.is_symlink()
            and "__version__"
            in repo_path(repo, p.relative_to(repo)).read_text(encoding="utf-8-sig")
        ]
    authority = repo_path(repo, cfg.get("version_file", "VERSION"))
    raw = authority.read_bytes()
    old = raw.decode("utf-8-sig").strip()
    if not SEMVER.fullmatch(old) or (version is not None and not SEMVER.fullmatch(version)):
        raise ValueError("invalid SemVer")
    target = version or old
    changes = {authority: (raw, raw.replace(old.encode(), target.encode()))}
    project = None
    for key, name in [
        *((k, cfg[k]) for k in DEFAULTS if k in cfg),
        *(("init", n) for n in cfg.get("python_init_files", [])),
    ]:
        path = repo_path(repo, name)
        raw = path.read_bytes()
        has_bom = raw.startswith(b"\xef\xbb\xbf")
        text = raw.decode("utf-8-sig")
        if key == "release_notes":
            if not re.search(rf"(?m)^##[ \t]+\[{re.escape(target)}\](?:\s|$)", text):
                raise ValueError(f"{name}: missing ## [{target}]")
            continue
        if key == "package_json":
            start, end = _json_version(text)
        elif key == "init":
            start, end = _python_version(text)
        else:
            if key == "pyproject":
                project = tomllib.loads(text).get("project", {}).get("name")
            elif key == "uv_lock" and project is None and (repo / "pyproject.toml").is_file():
                project = (
                    tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8-sig"))
                    .get("project", {})
                    .get("name")
                )
            start, end = _toml_version(text, key == "uv_lock", project)
        if text[start:end] != old:
            raise ValueError(f"{name}: expected {old}, got {text[start:end]}")
        updated = text[:start] + target + text[end:]
        if key in ("pyproject", "uv_lock") and target != old:
            _toml_version(updated, key == "uv_lock", project)
        changes[path] = (raw, (b"\xef\xbb\xbf" if has_bom else b"") + updated.encode("utf-8"))
    written = []
    try:
        for path, (before, after) in changes.items():
            if before != after:
                _replace(path, after)
                written.append(path)
    except OSError:
        for path in reversed(written):
            _replace(path, changes[path][0])
        raise
    return target


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--repo", type=Path, default=Path("."))
    p.add_argument("--config", default=".fleet-kit.json")
    p.add_argument("--check", action="store_true")
    p.add_argument("version", nargs="?")
    a = p.parse_args(argv)
    try:
        if a.check == (a.version is not None):
            raise ValueError("specify a version or --check")
        cfg = load_fleet_config(a.repo, a.config, required=a.config != ".fleet-kit.json")
        print(sync(a.repo, cfg.get("architecture", {}).get("version_sync"), a.version))
        return 0
    except (OSError, ValueError, SyntaxError, KeyError, TypeError, AttributeError) as exc:
        print(f"release: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
