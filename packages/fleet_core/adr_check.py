"""Check decision-record structure, numbering and per-commit coverage."""

if __name__ == "__main__" and not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "fleet_core"


import argparse
import builtins
import json
import os
import re
import sys
from collections import defaultdict
from pathlib import Path

from .config import FleetConfigError
from .domain_topology import _git
from .workspace_hygiene import placeholder

NAME = re.compile(r"([0-9]{4})-[a-z0-9]+(?:-[a-z0-9]+)*\.md")
ALT = r"alternatives\b|备选方案|替代方案|被否"
HEADING = re.compile(rf"^(##+) *(?:{ALT})", re.I | re.ASCII)
INLINE = re.compile(rf"^(?:[-*+]\s+|\*\*|__)?\s*(?:{ALT}|rejected\b)", re.I | re.ASCII)
EMPTY = re.compile(r"(?:tbd|todo|n/?a|none|无|待定|-{2,}|\.{3,})", re.I)
STRUCTURE_SHAPED = re.compile(
    r"^(?:\.github/workflows|\.sandcastle)/|(?:^|/)(?:"
    r"ci/|(?:\.gitlab-ci\.yml|Jenkinsfile|Dockerfile|pom\.xml|go\.mod|pnpm-workspace\.yaml)$|"
    r"openapi[^/]*\.(?:ya?ml|json)$|schema[^/]*\.(?:sql|json|ya?ml)$|migrations?/)"
)
SOURCE_SHAPED = re.compile(
    r"(?:^|/)(?:src|services|packages|plugins|integrations|pages|components|store|"
    r"[A-Za-z0-9_-]+Package|\.agents/skills|app|lib|pkg|internal|cmd|server|client|api|"
    r"frontend|backend)/"
    r"|^\.claude/skills/"
)
WAIVER = re.compile(r"^\s*No-ADR:\s*(\S.*)$", re.I | re.M)
DRAFT_TITLE = re.compile(
    r"^#\s*(?:[\[(【（]?\s*(?:draft|proposed|wip|草稿|提案|拟议)\s*[\])】）]?(?:\s*[:：\-—]|\s|$)"
    r"|.*[\[(【（]\s*(?:draft|proposed|wip|草稿|提案|拟议)\s*[\])】）]"
    r"|.*[-—]\s*(?:draft|proposed|wip|草稿|提案|拟议)\s*$)",
    re.I,
)


def _prose(raw):
    fence = None
    comment = False
    for line in raw.split("\n"):
        if fence:
            if re.match(rf"^\s{{0,3}}{re.escape(fence[0])}{{{len(fence)},}}\s*$", line):
                fence = None
            continue
        if m := re.match(r"^\s{0,3}(`{3,}|~{3,})", line):
            if m[1][0] == "`" and "`" in line[m.end() :]:
                pass
            else:
                fence = m[1]
                continue
        if comment:
            comment = "-->" not in line
        elif "<!--" in line:
            comment = "-->" not in line
            yield line.partition("<!--")[0]
        else:
            yield line


def _alternatives(lines):
    for i, line in enumerate(lines):
        if heading := HEADING.match(line.strip()):
            end = i + 1
            while end < len(lines):
                h = re.match(r"^(#+)\s", lines[end])
                if h and len(h[1]) <= len(heading[1]):
                    break
                end += 1
            return lines[i + 1 : end]
    return [line for line in lines if INLINE.match(line.strip())]


def _coverage(repo, mb, failures, notes):
    waived = flagged = 0
    span = f"{mb}..HEAD"
    fields = _git(repo, "log", "-z", "--format=%H%x00%s%x00%B", span, "--").split("\0")
    for sha, subject, body in zip(fields[0:-1:3], fields[1::3], fields[2::3], strict=True):
        changed = _git(
            repo,
            "diff-tree",
            "--no-commit-id",
            "--name-only",
            "-z",
            "-r",
            "-m",
            "--first-parent",
            "--root",
            sha,
        ).split("\0")
        if any(p.startswith("docs/adr/") for p in changed):
            continue
        structure = [p for p in changed if STRUCTURE_SHAPED.search(p)]
        source = [p for p in changed if SOURCE_SHAPED.search(p)]
        if not structure and not (source and re.match(r"^(?:feat|fix)(?:\(|!|:)", subject)):
            continue
        waiver = WAIVER.search(body.partition("\n")[2])
        if waiver and not placeholder(waiver[1].strip()):
            waived += 1
            notes.append(f'{sha[:8]} — "{subject}": waived ({waiver[1].strip()})')
        else:
            flagged += 1
            why = ", ".join((structure or source)[:3])
            failures.append(
                f'{sha[:8]} "{subject}" — a record looks owed: {why} changed, and '
                "`docs/adr/` is unchanged. Write or update one, or add a "
                "`No-ADR: <reason>` line in the commit body."
            )
    notes.append(
        f"coverage judged {len(fields) // 3} commit(s) in {span}"
        + (f", {waived} waived" if waived else "")
        + (f", {flagged} flagged" if flagged else "")
    )


def run_adr_check(repo=None, base=None, *, all=False) -> int:
    repo = Path(repo if repo is not None else os.getenv("AFK_ADR_ROOT", "."))
    explicit = base is not None
    if not explicit:
        base = os.getenv("AFK_ADR_BASE")
    failures, notes, nudges, advisories = [], [], [], []
    try:
        if base is not None and not base.strip() and (explicit or not all):
            raise FleetConfigError("empty --base or AFK_ADR_BASE; refusing to report success")
        mb = None
        if base and base.strip():
            mb = _git(repo, "merge-base", "--", base, "HEAD", optional=True)
            if not mb:
                raise FleetConfigError(
                    f"cannot resolve {base} in this checkout (CI needs fetch-depth: 0)"
                )
            mb = mb.strip()
        directory = repo / "docs/adr"
        if not directory.exists():
            print("adr check ok (no docs/adr — nothing to check)")
            return 0
        names = sorted(
            p.name
            for p in directory.iterdir()
            if not p.is_symlink()
            and p.is_file()
            and p.suffix == ".md"
            and not p.name.startswith(".")
        )
        review = set(names)
        if mb and not all:
            changed = _git(
                repo,
                "diff",
                "--no-renames",
                "--name-only",
                "--diff-filter=d",
                "-z",
                mb,
                "HEAD",
                "--",
                "docs/adr/",
            ).split("\0")
            review.intersection_update(p.removeprefix("docs/adr/") for p in changed)
        holders = defaultdict(list)
        drafts = 0
        hard = failures if all or mb else nudges
        for name in names:
            match = NAME.fullmatch(name)
            if match:
                holders[match[1]].append(name)
            if name not in review:
                continue
            if not match:
                hard.append(f"{name} — filename must be NNNN-slug.md")
                continue
            raw = (directory / name).read_text(encoding="utf-8-sig")
            lines = list(_prose(raw))
            title = next((s for s in lines if re.match(r"^#\s", s)), "")
            if DRAFT_TITLE.match(title.strip()):
                drafts += 1
                continue
            fm = re.match(r"^---\n(.*?)\n---", raw, re.S)
            if not any(
                re.match(r"(?:Status|状态)\s*[:：]\s*\S", s.strip()) for s in lines
            ) and not (fm and re.search(r"^\s*status\s*:\s*\S", fm[1], re.M | re.I)):
                hard.append(f"{name} — no `Status:` line")
            alt = _alternatives(lines)
            body = [re.sub(r"^\s*(?:[-*+]|\d+\.)\s*", "", s).strip() for s in alt]
            body = [s for s in body if s and not s.startswith("```")]
            if not alt:
                (failures if mb and not all else advisories).append(
                    f"{name} — no alternatives carried"
                )
            elif not body:
                hard.append(f"{name} — the alternatives section is empty")
            elif builtins.all(EMPTY.fullmatch(s) for s in body):
                hard.append(
                    f"{name} — the alternatives section is a placeholder "
                    f"({json.dumps(body[0], ensure_ascii=False)})"
                )
        for num, group in holders.items():
            if len(group) > 1:
                target = hard if all or review.intersection(group) else nudges
                target.append(f"number {num} is used by {len(group)} records ({', '.join(group)})")
        if mb:
            _coverage(repo, mb, failures, notes)
        else:
            notes.append(
                "coverage not evaluated (no --base) — pass `--base <ref>` to check coverage"
            )
    except (OSError, ValueError) as exc:
        print(f"adr check failed: {exc}", file=sys.stderr)
        return 1
    for label, messages in [("note", notes), ("nudge", nudges), ("advisory", advisories)]:
        for message in messages:
            print(f"adr: {label}: {message}")
    if failures:
        for failure in failures:
            print(f"adr: {failure}", file=sys.stderr)
        print(f"{len(failures)} problem(s) across {len(names)} record(s).", file=sys.stderr)
        return 1
    scope = (
        "structure enforced across the tree"
        if all
        else "structure enforced on this diff"
        if mb
        else "structure reported, not enforced — pass --base or --all to gate on it"
    )
    print(f"adr check ok ({len(names)} record(s), {drafts} draft(s) exempt; {scope})")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(allow_abbrev=False)
    p.add_argument("--repo")
    p.add_argument("--base", nargs="?", const="")
    p.add_argument("--all", action="store_true")
    try:
        return run_adr_check(**vars(p.parse_args(argv)))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)


if __name__ == "__main__":
    sys.exit(main())
