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

from .adr_evidence import new_decision
from .config import FleetConfigError
from .revision import commit, git
from .workspace_hygiene import placeholder

NAME = re.compile(r"([0-9]{4})-[a-z0-9]+(?:-[a-z0-9]+)*\.md")
ALT = r"alternatives\b|备选方案|替代方案|被否"
HEADING = re.compile(rf"^(##+) *(?:{ALT})", re.I | re.ASCII)
INLINE = re.compile(rf"^(?:[-*+]\s+|\*\*|__)?\s*(?:{ALT}|rejected\b)", re.I | re.ASCII)
EMPTY = re.compile(
    r"(?:(?:tbd|todo|n/?a|none|无|待定)[.。!！]*|-+[.。!！]*|\.+(?:[。!！][.。!！]*)?)",
    re.I,
)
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
WAIVER = re.compile(r"^[ \t]*No-ADR:[ \t]*(\S[^\r\n]*)\r?$", re.I | re.M)
DRAFT_TITLE = re.compile(
    r"^#\s*(?:[\[(【（]?\s*(?:draft|proposed|wip|草稿|提案|拟议)\s*[\])】）]?(?:\s*[:：\-—]|\s|$)"
    r"|.*[\[(【（]\s*(?:draft|proposed|wip|草稿|提案|拟议)\s*[\])】）]"
    r"|.*[-—]\s*(?:draft|proposed|wip|草稿|提案|拟议)\s*$)",
    re.I,
)
INLINE_STATUS = re.compile(r"^(?:\*\*)?(?:Status|状态)(?:\*\*)?\s*[:：]\s*(.+)$", re.I)
PROPOSAL_HEADING = re.compile(
    r"^##\s+(?:proposal|plan|migration\s+plan|implementation\s+plan|acceptance\s+criteria"
    r"|提议|方案|提案|计划|规划|迁移计划|实施计划|验收标准|验收条件|接受标准)\s*[:：]?$",
    re.I,
)
CONTEXT_H2 = re.compile(
    r"^##\s+(?:context|problem|background|motivation)\b"
    r"|^##\s+(?:上下文|背景|问题|动机|起因)",
    re.I,
)
DECISION_H2 = re.compile(
    r"^##\s+(?:decision|decisions)\b|^##\s+(?:决定|决策|裁决)",
    re.I,
)
CONSEQUENCES_H2 = re.compile(
    r"^##\s+(?:consequences?|trade-?offs?|impact)\b|^##\s+(?:后果|影响|结果|代价|权衡)",
    re.I,
)
REJECTED_REASON_H2 = re.compile(
    r"^##\s+(?:rejection\s+reason|reason|decision|risks?)\b"
    r"|^##\s+(?:否决原因|拒绝原因|原因|决定|决策|风险)",
    re.I,
)
REJECTED_STATUS = re.compile(r"^(?:rejected|已否决|否决)(?:\b|\s|[:：\-—]|$)", re.I)
DRAFT_STATUS = re.compile(r"^(?:draft|proposed|wip|草稿|提案|拟议)(?:\b|\s|[:：\-—]|$)", re.I)
ACCEPTED_STATUS = re.compile(
    r"^(?:accepted|active|implemented|已采纳|已接受|已实现|采纳|生效)(?:\b|\s|[:：\-—]|$)",
    re.I,
)


def _heading_base(line):
    return re.sub(r"[（(].*$", "", line.strip()).rstrip()


def _section_body(lines, pattern):
    for i, line in enumerate(lines):
        base = _heading_base(line)
        if base.startswith("## ") and pattern.match(base):
            end = i + 1
            while end < len(lines):
                if re.match(r"^#{1,2}\s", lines[end].strip()):
                    break
                end += 1
            return lines[i + 1 : end]
    return []


def _non_empty_prose(lines):
    out = []
    for line in lines:
        cleaned = re.sub(r"^\s*(?:[-*+]|\d+\.)\s*", "", line).strip()
        if cleaned and not cleaned.startswith("```"):
            out.append(cleaned)
    return out


def _unquote_yaml_scalar(value: str) -> str:
    s = value.strip()
    if len(s) >= 2 and s[0] in ("'", '"'):
        quote = s[0]
        end = 1
        while end < len(s):
            if s[end] == quote and (quote == "'" or s[end - 1] != "\\"):
                return s[1:end].strip()
            end += 1
        return s.strip(quote).strip()
    return re.sub(r"(?:^|\s)#.*$", "", s).strip()


def _extract_status(raw, lines):
    fm = re.match(r"^---\n(.*?)\n---", raw, re.S)
    fm_status = None
    fm_reason = ""
    if fm:
        if m := re.search(r"^\s*status\s*:\s*([^\r\n]+)", fm[1], re.M | re.I):
            fm_status = _unquote_yaml_scalar(m[1])
        if r := re.search(r"^\s*reason\s*:\s*([^\r\n]+)", fm[1], re.M | re.I):
            fm_reason = _unquote_yaml_scalar(r[1])
    inline_status = None
    for line in lines:
        if re.match(r"^ {0,3}##\s", line):
            break
        if m := INLINE_STATUS.match(line.strip()):
            inline_status = re.sub(r"^(\*\*|__)|(\*\*|__)$", "", m[1].strip()).strip()
            break
    raw_status = fm_status or inline_status
    if not raw_status:
        return None, "", ""
    if DRAFT_STATUS.match(raw_status):
        return "draft", raw_status, fm_reason
    if REJECTED_STATUS.match(raw_status):
        inline_reason = ""
        if m := re.match(r"^(?:rejected|已否决|否决)\s*(?:—|--|-|:|：)\s*(.+)$", raw_status, re.I):
            inline_reason = m[1].strip()
        return "rejected", raw_status, inline_reason or fm_reason
    if ACCEPTED_STATUS.match(raw_status):
        return "accepted", raw_status, fm_reason
    return "other", raw_status, fm_reason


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


def _range(repo, base):
    """Resolve once. A truncated or substituted graph cannot establish coverage."""
    if git(repo, "rev-parse", "--is-shallow-repository").strip() != b"false":
        raise FleetConfigError("ADR coverage needs full history (fetch-depth: 0)")
    grafts = os.fsdecode(git(repo, "rev-parse", "--git-path", "info/grafts").rstrip(b"\n"))
    if os.path.lexists(repo / grafts) or git(repo, "replace", "--list"):
        raise FleetConfigError("ADR coverage requires original commit ancestry")
    tip = commit(repo, "HEAD")
    requested = (
        git(repo, "rev-parse", "--verify", "--end-of-options", base + "^{commit}").decode().strip()
    )
    common = git(repo, "merge-base", "--all", "--", requested, tip).decode().splitlines()
    if len(common) != 1:
        raise FleetConfigError("ADR coverage needs one merge base")
    return common[0], requested, tip


def _changes(repo, sha, parents):
    # The union identifies work needing review. Only an ADR changed against
    # every parent can document work done by the merge itself.
    pairs = [(p, sha) for p in parents] or [("--root", sha)]
    diffs = []
    for pair in pairs:
        raw = git(
            repo,
            "diff-tree",
            "--no-commit-id",
            "--no-renames",
            "--name-only",
            "-z",
            "-r",
            *pair,
            "--",
        )
        diffs.append(set(os.fsdecode(raw).split("\0")) - {""})
    return sorted(set.union(*diffs)), set.intersection(*diffs)


def _has_substantive_section(lines, pattern):
    prose = _non_empty_prose(_section_body(lines, pattern))
    return bool(prose) and not builtins.all(EMPTY.fullmatch(s) for s in prose)


def _record(raw):
    """Return status_kind, hard errors, missing-alternatives, and pillar advisories."""
    lines = list(_prose(raw))
    title = next((s for s in lines if re.match(r"^ {0,3}#\s", s)), "")
    status_kind, _raw_status, status_reason = _extract_status(raw, lines)
    if DRAFT_TITLE.match(title.strip()) or status_kind == "draft":
        return "draft", [], [], []
    errors = []
    missing_alt = []
    pillar_advisories = []
    if status_kind is None:
        errors.append("no `Status:` line")
    h2_bases = [_heading_base(line) for line in lines if re.match(r"^ {0,3}##\s", line)]
    if status_kind == "accepted":
        for h2 in h2_bases:
            if PROPOSAL_HEADING.match(h2):
                errors.append(f"settled record retains proposal heading `{h2}`")
        if not _has_substantive_section(lines, CONTEXT_H2):
            pillar_advisories.append("no context/problem section carried")
        if not _has_substantive_section(lines, DECISION_H2):
            pillar_advisories.append("no decision section carried")
        if not _has_substantive_section(lines, CONSEQUENCES_H2):
            pillar_advisories.append("no consequences section carried")
    elif status_kind == "rejected":
        reason_lines = _non_empty_prose(_section_body(lines, REJECTED_REASON_H2))
        if status_reason:
            if EMPTY.fullmatch(status_reason):
                quoted = json.dumps(status_reason, ensure_ascii=False)
                errors.append(f"rejected record reason is a placeholder ({quoted})")
        elif not reason_lines or builtins.all(EMPTY.fullmatch(s) for s in reason_lines):
            errors.append("rejected record requires a non-placeholder reason")
        if not _has_substantive_section(lines, CONTEXT_H2):
            pillar_advisories.append("no context/problem section carried")
    alt = _alternatives(lines)
    body = _non_empty_prose(alt)
    if alt and not body:
        errors.append("the alternatives section is empty")
    elif body and builtins.all(EMPTY.fullmatch(s) for s in body):
        errors.append(
            f"the alternatives section is a placeholder ({json.dumps(body[0], ensure_ascii=False)})"
        )
    if not alt:
        missing_alt.append("no alternatives carried")
    return status_kind or "unknown", errors, missing_alt, pillar_advisories


def _text(repo, oid):
    return git(repo, "cat-file", "blob", oid.decode()).decode("utf-8-sig").replace("\r\n", "\n")


def _parent_records(repo, parents):
    seen = set()
    for parent in parents:
        for entry in git(repo, "ls-tree", "-rz", parent, "--", "docs/adr/").split(b"\0"):
            if entry.endswith(b".md") and entry.startswith((b"100644 blob ", b"100755 blob ")):
                oid = entry.split(b"\t", 1)[0].split()[2]
                if oid not in seen:
                    seen.add(oid)
                    yield _text(repo, oid)


def _decision(repo, sha, parents, owned):
    for path in sorted(owned):
        if not path.startswith("docs/adr/") or not NAME.fullmatch(path.removeprefix("docs/adr/")):
            continue
        entry = git(repo, "ls-tree", sha, "--", path)
        if not entry.startswith((b"100644 blob ", b"100755 blob ")):
            continue
        raw = _text(repo, entry.split()[2])
        status_kind, errors, missing_alt, _pillars = _record(raw)
        if status_kind == "accepted" and not errors and not missing_alt:
            if new_decision(raw, _parent_records(repo, parents)):
                return True
    return False


def _coverage(repo, mb, requested, head, failures, notes):
    waived = flagged = 0
    span = f"{mb}..{head}"
    # Name-only diffs can succeed with a missing blob in a partial checkout.
    # Do not combine these walks: the negative endpoint of the span removes
    # the prior tree and shared blobs even if the tree is requested explicitly.
    for selection in (f"{mb}^{{tree}}", span):
        objects = git(
            repo, "rev-list", "--objects", "--missing=print", "--no-object-names", selection, "--"
        )
        if any(item.startswith(b"?") for item in objects.splitlines()):
            raise FleetConfigError("ADR coverage needs complete delivery objects")
    raw = git(
        repo,
        "log",
        "--no-notes",
        "--no-show-signature",
        "--reverse",
        "--topo-order",
        "-z",
        "--format=%H%x00%T%x00%P%x00%s%x00%b",
        span,
        "--",
    )
    if raw and not raw.endswith(b"\0"):
        raise FleetConfigError("incomplete coverage history")
    fields = os.fsdecode(raw).split("\0")[:-1]
    previous, previous_tree = mb, None
    linear = mb == requested
    covered = False
    for sha, tree, ancestry, subject, body in zip(*[iter(fields)] * 5, strict=True):
        parents = ancestry.split()
        if (
            sha == head
            and parents == [requested, previous]
            and tree == previous_tree
            and covered
            and linear
            and not failures
        ):
            notes.append(f"integration {head} reuses {previous} from {requested}")
            previous = sha
            continue
        linear &= parents == [previous]
        previous, previous_tree = sha, tree
        changed, owned = _changes(repo, sha, parents)
        structure = [p for p in changed if STRUCTURE_SHAPED.search(p)]
        source = [p for p in changed if SOURCE_SHAPED.search(p)]
        if not structure and not source:
            continue
        covered = True
        if _decision(repo, sha, parents, owned):
            continue
        waiver = WAIVER.search(body)
        reason = waiver[1].strip() if waiver else ""
        if reason and not placeholder(reason):
            waived += 1
            notes.append(f'{sha[:8]} — "{subject}": waived ({reason})')
        else:
            flagged += 1
            why = ", ".join((structure or source)[:3])
            failures.append(
                f'{sha[:8]} "{subject}" — a record looks owed: {why} changed, and '
                "no decision covers this commit. Write or update a record, or add a "
                "`No-ADR: <reason>` line in the commit body."
            )
    if previous != head:
        raise FleetConfigError("incomplete coverage span")
    notes.append(
        f"coverage judged {len(fields) // 5} commit(s) in {span}"
        + (f", {waived} waived" if waived else "")
        + (f", {flagged} flagged" if flagged else "")
    )


def run_adr_check(repo=None, base=None, *, all=False, require_decision_skeleton=False) -> int:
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
            mb, requested, head = _range(repo, base)
        directory = repo / "docs/adr"
        if not directory.exists():
            if mb and git(repo, "ls-tree", mb, "--", "docs/adr"):
                raise FleetConfigError("decision directory disappeared from the delivery")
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
            changed = os.fsdecode(
                git(
                    repo,
                    "diff",
                    "--no-renames",
                    "--name-only",
                    "--diff-filter=d",
                    "-z",
                    mb,
                    head,
                    "--",
                    "docs/adr/",
                )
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
            status_kind, errors, missing_alt, pillar_advisories = _record(raw)
            drafts += int(status_kind == "draft")
            hard.extend(f"{name} — {issue}" for issue in errors)
            if missing_alt:
                target = failures if mb and not all else advisories
                target.extend(f"{name} — {issue}" for issue in missing_alt)
            if pillar_advisories:
                target = failures if (mb and not all and require_decision_skeleton) else advisories
                target.extend(f"{name} — {issue}" for issue in pillar_advisories)
        for num, group in holders.items():
            if len(group) > 1:
                target = hard if all or review.intersection(group) else nudges
                target.append(f"number {num} is used by {len(group)} records ({', '.join(group)})")
        if mb:
            _coverage(repo, mb, requested, head, failures, notes)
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
    p.add_argument("--require-decision-skeleton", action="store_true")
    try:
        return run_adr_check(**vars(p.parse_args(argv)))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)


if __name__ == "__main__":
    sys.exit(main())
