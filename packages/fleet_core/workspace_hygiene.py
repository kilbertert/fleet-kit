"""Check repository hygiene and the evidence attached to a commit range."""

if __name__ == "__main__" and not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "fleet_core"


import argparse
import json
import os
import re
import sys
from pathlib import Path

from .config import FleetConfigError, load_fleet_config, repo_path
from .domain_topology import _git, default_ref

PLACEHOLDERS = set(
    (
        "tbd todo wip fixme placeholder pending none null nil n/a na xxx ok pass passed yes no same"
    ).split()
)
DEFAULT_TICKET_PATTERNS = (r"\b[A-Z]{2,}[A-Z0-9]*-\d+\b", r"(?<![A-Za-z0-9_/#])#\d+\b")
_NON_TICKET_PREFIXES = frozenset(
    {
        "UTF",
        "SHA",
        "MD",
        "ADR",
        "RH",
        "PEP",
        "RFC",
        "ISO",
        "HTTP",
        "HTTPS",
        "TLS",
        "SSL",
        "AES",
        "RSA",
        "ECDSA",
        "CVE",
        "CWE",
        "IEEE",
        "POSIX",
        "ANSI",
        "ASCII",
        "TCP",
        "UDP",
        "IPV",
        "HTML",
        "CSS",
        "JSON",
        "YAML",
        "XML",
        "SQL",
        "CPU",
        "GPU",
        "ARM",
        "WIN",
        "MAC",
        "NODE",
        "JAVA",
        "JDK",
        "JRE",
        "ES",
    }
)


def check_forbidden_tracked_paths(repo, paths=(".sdlc-run", ".cache/sdlc")):
    if not paths:
        return []
    tracked = _git(repo, "--literal-pathspecs", "ls-files", "-z", "--", *paths)
    return [f"forbidden tracked path: {p}" for p in tracked.split("\0") if p]


def _skills(root, allowed=()):
    result = {}
    if not root.exists():
        return result
    for path in root.iterdir():
        if path.name.startswith("."):
            continue
        if path.is_symlink():
            target = os.readlink(path)
            # Compare the literal bridge before following it: resolution alone allows re-entry.
            if not any(
                target == os.path.relpath(folder / path.name, root)
                for folder in allowed
                if folder != root
            ):
                raise ValueError(f"unexpected skill target: {path}")
            if (root / target).is_symlink():
                raise ValueError(f"linked skill target: {path}")
        if not path.is_dir():
            if path.is_symlink():
                raise ValueError(f"invalid skill directory: {path}")
            continue
        md = path / "SKILL.md"
        if md.is_symlink() or not md.is_file():
            raise ValueError(f"missing or linked {md}")
        result[path.name] = path.resolve()
    return result


def check_workspace_skills(repo, mode="auto"):
    if not mode:
        return []
    try:
        manifest, native, legacy = (
            repo_path(repo, p) for p in (".agents/skills.json", ".agents/skills", ".claude/skills")
        )
        if not manifest.is_file():
            if mode == "auto" and not native.exists() and not legacy.exists():
                return []
            stranded = _skills(legacy)
            return [
                "missing .agents/skills.json"
                + (f"; stranded skills: {sorted(stranded)}" if stranded else "")
            ]
        data = json.loads(manifest.read_bytes())
        entries = data.get("entries") if isinstance(data, dict) else None
        if not isinstance(entries, list) or not entries:
            return ["expected non-empty .agents/skills.json entries"]
        roots = []
        for entry in entries:
            path = entry.get("path") if isinstance(entry, dict) else None
            if not isinstance(path, str) or not path.strip():
                return ["invalid skill manifest entry"]
            root = repo_path(repo, path)
            if not root.is_dir():
                return [f"missing skills directory: {path}"]
            roots.append(root)
        allowed = [*roots, legacy]
        declared = {}
        for root in roots:
            for name, target in _skills(root, allowed).items():
                if name in declared:
                    return [f"duplicate skill: {name}"]
                declared[name] = target
        actual = _skills(native, allowed)
        for name, target in _skills(legacy).items():
            if actual.get(name) != target:
                return [f"stranded skill: {name}"]
        if not actual or actual != declared:
            return [
                f"skill manifest mismatch: declared={sorted(declared)}, installed={sorted(actual)}"
            ]
        return []
    except (OSError, RuntimeError, ValueError) as exc:
        return [f"workspace skills: {exc}"]


_ACTIVE_LESSONS_HEADING = re.compile(r"(?i)^#{2,}\s*(?:active\s+)?lessons?\b")


def _lesson_text(path):
    raw = path.read_text(encoding="utf-8")
    out = []
    for section in re.split(r"(?m)(?=^#{2,}\s)", raw):
        lines = section.splitlines()
        active_yaml = bool(lines and _ACTIVE_LESSONS_HEADING.match(lines[0].strip()))
        fence = fence_lang = None
        for line in lines:
            if fence:
                if re.match(rf"^\s{{0,3}}{re.escape(fence[0])}{{{len(fence)},}}\s*$", line):
                    fence = fence_lang = None
                elif active_yaml and fence_lang in ("yaml", "yml"):
                    out.append(line)
                continue
            if m := re.match(r"^\s{0,3}(`{3,}|~{3,})\s*([^\s`~]*)", line):
                if m[1][0] == "`" and "`" in line[m.end() :]:
                    out.append(line)
                else:
                    fence, fence_lang = m[1], m[2].lower()
                continue
            out.append(line)
    return "\n".join(out)


def _lesson_entries(text):
    for section in re.split(r"(?m)(?=^#{2,}\s)", text):
        if m := re.search(r"(?m)^([ \t]*)- +[\w-]+:.*\n\1  +[\w-]+:", section):
            indent = re.escape(m.group(1))
            yield from re.split(rf"(?m)(?=^{indent}- +[\w-]+:)", section)
        else:
            yield section


def check_lessons_hygiene(repo):
    text = _lesson_text(repo_path(repo, "LESSONS.md"))
    errors = []
    for entry in _lesson_entries(text):
        seen = re.search(r"(?im)^\s*(?:-\s*)?seen\s*[:=]\s*(\d+)", entry)
        dest = re.search(r"(?im)^\s*(?:-\s*)?graduated_to:[ \t]*([^\n#]*)", entry)
        name = dest[1].strip(" \t'\"\x60").split("::")[0] if dest else ""
        if name.lower() in ("", "null", "none", "~"):
            if seen and int(seen[1]) >= 3:
                errors.append("seen >= 3 requires graduated_to")
        else:
            try:
                if not repo_path(repo, name).is_file():
                    errors.append(f"missing graduated_to path: {name}")
            except FleetConfigError as exc:
                errors.append(f"invalid graduated_to: {exc}")
    return errors


def commit_range(repo, base, head):
    refs = []
    for ref in (base, head):
        if not ref or ref.startswith("-"):
            raise ValueError("expected non-option base and head refs")
        refs.append(
            _git(repo, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}").strip()
        )
    return _git(repo, "merge-base", "--end-of-options", *refs).strip(), refs[1]


def placeholder(value):
    clean = value.lower().strip(" .!?:;[]()-")
    return not clean or clean in PLACEHOLDERS or re.search(r"<[^>]+>", value)


def _extract_field_values(body, key):
    header_re = re.compile(rf"(?i)^{re.escape(key)}:[ \t]*(.*)$")
    values = []
    lines = body.splitlines()
    i = 0
    while i < len(lines):
        m = header_re.match(lines[i])
        if not m:
            i += 1
            continue
        parts = [m.group(1).strip()] if m.group(1).strip() else []
        i += 1
        while i < len(lines) and (lines[i].startswith((" ", "\t")) or not lines[i].strip()):
            if lines[i].strip():
                parts.append(lines[i].strip())
            elif parts:
                break
            i += 1
        values.append(" ".join(parts))
    return values


def _ledger_errors(message, config):
    field = config.get("ticket_field", "Ticket").rstrip(":")
    custom_patterns = "ticket_patterns" in config
    patterns = config.get("ticket_patterns", list(DEFAULT_TICKET_PATTERNS))

    def tickets(text):
        found = set()
        for pat in patterns:
            for m in re.finditer(pat, text):
                token = m.group()
                if not custom_patterns and "-" in token:
                    prefix = token.split("-", 1)[0]
                    if prefix.upper() in _NON_TICKET_PREFIXES:
                        continue
                found.add(token.lower())
        return found

    ids = tickets(message)
    if (
        config["mode"] == "tagged"
        and not ids
        and not re.search(rf"(?im)^\s*{re.escape(field)}:", message)
    ):
        return []
    errors = []
    body = message.partition("\n")[2]
    for key in dict.fromkeys([field, *config.get("required_fields", [])]):
        values = _extract_field_values(body, key.rstrip(":"))
        if len(values) != 1 or placeholder(values[0]):
            errors.append(f"missing, duplicate or placeholder ledger field: {key}")
        elif key == field and patterns and not tickets(values[0]):
            errors.append(f"invalid {key}")
    if config.get("single_ticket_per_commit", True) and len(ids) > 1:
        errors.append("multiple tickets in commit")
    return errors


def check_commit_ledger_range(repo, base, head, config):
    if config.get("mode", "off") == "off":
        return []
    if not base:
        raise ValueError("commit_ledger requires --base or default_branch")
    start, end = commit_range(repo, base, head)
    log = _git(repo, "log", "-z", "--format=%H %P%n%B", f"{start}..{end}", "--")
    field = config.get("ticket_field", "Ticket").rstrip(":")
    errors = []
    for record in filter(None, log.split("\0")):
        header, _, message = record.partition("\n")
        sha, *parents = header.split()
        merge_body = message.partition("\n")[2]
        has_tagged_body = bool(re.search(rf"(?im)^\s*{re.escape(field)}:", merge_body))
        if (
            len(parents) > 1
            and config.get("exempt_merge_commits", True)
            and re.match(r"Merge (?:branch|remote-tracking branch|pull request|tag) ", message)
            and not has_tagged_body
        ):
            continue
        errors.extend(f"{sha[:10]}: {e}" for e in _ledger_errors(message, config))
    return errors


def check(repo, policy, base, head="HEAD", *, all=False):
    errors = check_forbidden_tracked_paths(repo, policy.get("forbidden_tracked_paths", []))
    errors += check_workspace_skills(repo, policy.get("workspace_skills", False))
    if policy.get("lessons_check"):
        errors += check_lessons_hygiene(repo)
    ledger = policy.get("commit_ledger", {})
    if all and base is None and ledger.get("mode", "off") != "off":
        print("workspace: commit_ledger range not evaluated (no --base)", file=sys.stderr)
        return errors
    return errors + check_commit_ledger_range(repo, base, head, ledger)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--repo", type=Path, default=Path("."))
    p.add_argument("--config", default=".fleet-kit.json")
    p.add_argument("--base")
    p.add_argument("--head", default="HEAD")
    p.add_argument("--all", action="store_true")
    p.add_argument("--json", action="store_true")
    a = p.parse_args(argv)
    try:
        cfg = load_fleet_config(a.repo, a.config, required=True)
        policy = cfg.get("policy_gate", {}).copy()
        if a.all:
            policy.setdefault("forbidden_tracked_paths", [".sdlc-run", ".cache/sdlc"])
            policy.setdefault("workspace_skills", "auto")
            policy.setdefault("lessons_check", (a.repo / "LESSONS.md").exists())
        errors = check(
            a.repo,
            policy,
            a.base or default_ref(a.repo, cfg.get("default_branch")),
            a.head,
            all=a.all,
        )
    except (OSError, ValueError) as exc:
        errors = [str(exc)]
    print(
        json.dumps(dict(ok=not errors, errors=errors))
        if a.json
        else "\n".join(errors) or "workspace ok"
    )
    return int(bool(errors))


if __name__ == "__main__":
    sys.exit(main())
