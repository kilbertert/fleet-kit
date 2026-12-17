"""Audit the merge-base diff for removed evidence and weakened gates."""

if __name__ == "__main__" and not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "fleet_core"


import argparse
import ast
import json
import re
import sys
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from decimal import Decimal
from itertools import zip_longest
from pathlib import Path

from .domain_topology import _git
from .workspace_hygiene import commit_range, placeholder

RULES = {"RH-1", "RH-4", "RH-13", "RH-14", "RH-15"}
JS_FILES = {".ts", ".tsx", ".js", ".jsx", ".vue", ".mjs", ".cjs", ".mts", ".cts"}
CODE = {".py", ".java", ".go", ".rs", *JS_FILES}
TEST_DIR = re.compile(r"(?:^|/)(?:tests?|__tests__)/")
DISCOVERY = re.compile(
    r"(?:^|/)test_[^/]+\.py$|_test\.(?:py|go)$|\.(?:test|spec)\.(?:[cm]?[jt]s|[jt]sx|vue)$|"
    r"(?:Test|Tests|TestCase|IT)\.java$|(?:^|/)Test[^/]*\.java$"
)
TEST_PATH = re.compile(TEST_DIR.pattern + "|" + DISCOVERY.pattern)
TEST = re.compile(
    r"\b(?:def\s+test_\w+|func\s+Test\w+)\s*\(|@(?:ParameterizedTest|Test)\b|#\[test\]|"
    r"(?<![\w$.])(?:it|test)(?:\.(?:each|concurrent|parallel|serial))*\s*\("
)
SKIP = re.compile(
    r"(?:@|pytestmark\s*=\s*\[?\s*)pytest\.mark\.(?:skip(?:if)?|xfail)\b|pytest\.(?:skip|xfail)\s*\(|"
    r"self\.skipTest\s*\(|@unittest\.skip(?:If|Unless)?\b|"
    r"\b(?:it|test|describe)(?:\.\w+)*\.(?:skip|only)\s*\(|\b(?:xit|xdescribe)\s*\(|"
    r"t\.Skip(?:f|Now)?\s*\(|@(?:Disabled|Ignore)\b|#\[ignore\]"
)
STUB = re.compile(
    r"\b(?:NotImplementedError|UnsupportedOperationException)\b|\b(?:todo|unimplemented)!\s*\("
)
ASSERT = re.compile(r"\b(?:assert(?:_\w+|[A-Z]\w*)?!?|expect)\s*(?:\(|\s)")
TRIVIAL = re.compile(
    r"\b(?:assert(?:True)?!?\s*[\s(]*(?:True|true|1|(\w+)\s*==\s*\1)\s*[);]*(?:\s*,.*)?$|"
    r"expect\s*\(\s*(true|false|\d+)\s*\)\s*\.\s*toBe\s*\(\s*\2\s*\)|"
    r"expect\s*\(\s*(?:true|[1-9]\d*)\s*\)\s*\.\s*toBeTruthy\s*\(\s*\)|assert\w*.*\bor True\b)"
)
PRAGMA = re.compile(
    r"#\s*(?:(?:ruff|flake8):\s*)?noqa\b|"
    r"#\s*(?:type:\s*ignore|pyright:\s*ignore|mypy:\s*ignore-errors|pylint:\s*disable)\b|"
    r"//\s*@ts-(?:ignore|expect-error)\b|(?:/\*|//)\s*eslint-disable\b"
)
BYPASS = re.compile(
    r"--(?:no-verify|passWithNoTests)\b|"
    r"""\bgit[\s'",\[]+commit\b[^;&|]*[\s'"]-n\b|(?:LEFTHOOK|HUSKY)["']?\s*[:=]\s*["']?0\b|"""
    r"""-D(?:skipTests|maven\.test\.skip)\b(?:\s*=\s*["']?true\b|(?!\s*=))|"""
    r"<(?:skipTests|maven\.test\.skip)>\s*true\b|"
    r"""(?:continue-on-error|allow_failure)["']?:\s*["']?true\b|\[(?:skip ci|ci skip)\]""",
    re.I,
)
LIMIT = re.compile(
    r"""(?:\b(full_floor|docs_floor|min_tests|max_skipped)["']?\s*[:=]\s*|"""
    r"""--(floor|max-skipped)(?:=|\s+|["']\s*,\s*))["']?"""
    r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)(?![\w.])"
)
QUOTED = r""""(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'"""
SHELL = re.compile(QUOTED + r"|(?P<comment>(?<!\S)#.*)")
PY = re.compile(r"""(?P<open>"{3}|'{3})|""" + QUOTED + r"|(?P<comment>#.*)")
C_COMMENT = r"(?P<comment>//.*|/\*)"
JS = re.compile(C_COMMENT + r"|(?P<open>\x60)|" + QUOTED + r"|[{}]|/")
JS_REGEX = re.compile(r"/(?:\\.|[^/\\[]|\[(?:\\.|[^\]\\])*\])+/[a-z]*")
RUST = re.compile(C_COMMENT + r"""|(?P<open>b?r#*")|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])'""")
TEMPLATE = re.compile(r"\\.|\x60|\$\{")


def _code(text, suffix, stack):
    """Keep literal contents for command checks but mask them for code checks."""
    js = suffix in JS_FILES
    lexer = PY if suffix == ".py" else RUST if suffix == ".rs" else JS
    code, command = [], []
    pragma = stub = False
    pos = 0
    while pos < len(text):
        closing = stack[-1] if stack else None
        if closing and closing != "}":
            if closing == "\x60" and js:
                token = TEMPLATE.search(text, pos)
                end = token.end() if token else len(text)
                if token and token[0] == "${":
                    stack.append("}")
                elif token and token[0] == closing:
                    stack.pop()
            else:
                idx = text.find(closing, pos)
                while idx >= 0 and suffix == ".py" and (idx - len(text[:idx].rstrip("\\"))) % 2:
                    idx = text.find(closing, idx + 1)
                end = len(text) if idx < 0 else idx + len(closing)
                if idx >= 0:
                    stack.pop()
            if closing != "*/":
                command.append(text[pos:end])
            pos = end
            continue
        token = lexer.search(text, pos)
        prefix = text[pos : token.start() if token else None]
        command.append(prefix)
        code.append(prefix)
        if not token:
            break
        value = token[0]
        pos = token.end()
        if token["comment"]:
            pragma |= bool(PRAGMA.match(text, token.start()))
            stub |= bool(
                re.match(r"#\s*(?:TODO|FIXME)\b", value, re.I) and re.search(r"\bpass\s*$", prefix)
            )
            if value == "/*":
                stack.append("*/")
            code.append(" ")
            command.append(" ")
            continue
        if (
            value == "/"
            and js
            and re.search(
                r"(?:^|=>|[=(:,!&|?;\[\{]|\b(?:return|throw|case))\s*$", text[: token.start()]
            )
            and (regex := JS_REGEX.match(text, token.start()))
        ):
            pos = regex.end()
            code.append(" ")
            continue
        command.append(value)
        if value in ("{", "}", "/"):
            if closing == "}" and value == "{":
                stack.append("}")
            elif closing == "}" and value == "}":
                stack.pop()
            code.append(value)
            continue
        if token["open"]:
            stack.append('"' + value.count("#") * "#" if suffix == ".rs" else value)
        stub |= bool(
            re.match(r"""["']not implemented\b""", value, re.I)
            and re.search(r"throw\s+new\s+Error\s*\(\s*$", prefix)
        )
        code.append('""')
    return "".join(code).strip(), "".join(command), pragma, stub


@dataclass(frozen=True)
class Finding:
    file_path: str
    line: int
    rule: str
    detail: str


@dataclass
class Report:
    findings: list
    waived_findings: list
    allow_reason: str

    @property
    def ok(self):
        return not self.findings

    def to_dict(self):
        return dict(ok=self.ok, **asdict(self))


def _path(name):
    if name.startswith('"'):
        # With core.quotepath=off Git still quotes tabs and double quotes, not Unicode.
        return ast.literal_eval(name)
    return name


def scan_diff_for_gate_integrity(
    diff_text, *, commit_messages=(), allow_rules=(), allow_reason=None
):
    allowed = set(allow_rules)
    reason = (allow_reason or "").strip()
    if not allowed <= RULES or allowed and (placeholder(reason) or reason.lower() == "test"):
        raise ValueError("expected known --allow-rule and concrete --allow-reason")
    findings = []
    removed = defaultdict(list)
    limits = defaultdict(lambda: {"-": [], "+": []})
    new_files = set()
    path = old = ""
    positions = {}
    for raw in diff_text.split("\n"):
        if raw.startswith("diff --git "):
            positions = {}
            path = old = ""
        elif raw.startswith("rename from "):
            old = _path(raw[12:])
        elif raw.startswith("rename to "):
            path = _path(raw[10:])
            if (TEST_DIR.search(old) and not TEST_DIR.search(path)) or (
                DISCOVERY.search(old) and not DISCOVERY.search(path)
            ):
                findings.append(Finding(old, 1, "RH-1", f"test moved to {path}"))
        elif not positions and raw.startswith("--- "):
            old = _path(raw[4:].split("\t")[0]).removeprefix("a/")
        elif not positions and raw.startswith("+++ "):
            path = _path(raw[4:].split("\t")[0]).removeprefix("b/")
            if path == "/dev/null":
                path = old
            elif old == "/dev/null":
                new_files.add(path)
        elif hunk := re.match(r"@@ -(\d+)(?:,\d+)? \+(\d+)", raw):
            positions = {"-": int(hunk[1]), "+": int(hunk[2])}
            state = {"+": [], "-": []}
        elif positions and raw and raw[0] in "+- ":
            sign, text = raw[0], raw[1:]
            suffix = Path(path).suffix
            code = text.strip()
            for side in "+-" if sign == " " else sign:
                line = positions[side]
                positions[side] += 1
                if suffix in CODE:
                    code, command, pragma, stub = _code(text, suffix, state[side])
            if sign == " ":
                continue
            is_test = TEST_PATH.search(path)
            if is_test or suffix == ".rs":
                identities = []
                for test in TEST.finditer(code):
                    identities.append(("RH-1", test.group()))
                if is_test and ASSERT.search(code) and not TRIVIAL.search(code):
                    identities.append(("RH-13", "assertion"))
                    if re.search(
                        r"==|!=|<=|>=|assertEquals|assertEqual\(|\.to(?:Be|Equal)\(", code
                    ):
                        identities.append(("RH-13", "comparison"))
                for key in identities:
                    removed[path, *key].append((sign, line))
                if sign == "+" and SKIP.search(code):
                    findings.append(Finding(path, line, "RH-1", "test disabled or focused"))
                if is_test and sign == "+" and TRIVIAL.search(code):
                    findings.append(Finding(path, line, "RH-13", "weak assertion"))
            if suffix in CODE:
                if sign == "+" and (
                    pragma or re.search(r"@SuppressWarnings\s*\(|#!?\[allow\s*\(", code)
                ):
                    findings.append(Finding(path, line, "RH-13", "diagnostic suppression"))
                if sign == "+" and not is_test and (stub or STUB.search(code)):
                    findings.append(Finding(path, line, "RH-4", "unimplemented statement"))
                if is_test:
                    # Assertions and fixtures can describe policy values without applying them.
                    continue
            elif suffix in (".md", ".mdx", ".rst") or code.startswith(("#", "//", "<!--")):
                continue
            else:
                command = SHELL.sub(lambda m: "" if m["comment"] else m[0], code)
            if sign == "+" and BYPASS.search(command):
                findings.append(Finding(path, line, "RH-14", "gate bypass"))
            for match in LIMIT.finditer(command):
                key = (match[1] or match[2]).replace("-", "_")
                try:
                    value = Decimal(match[3])
                except ArithmeticError as exc:
                    raise ValueError(f"invalid numeric threshold: {match[3]}") from exc
                limits[path, key][sign].append((value, line))
    for (path, rule, name), events in removed.items():
        lost = [n for sign, n in events if sign == "-"]
        if name == "comparison":
            totals = removed[path, rule, "assertion"]
            if sum(1 if s == "+" else -1 for s, _ in totals) < 0:
                continue
        for n in lost[sum(s == "+" for s, _ in events) :]:
            findings.append(Finding(path, n, rule, f"removed {name}"))
    for (path, key), sides in limits.items():
        maximum = key == "max_skipped"
        # Match the strictest constraints first; reordering cannot hide a weaker gate.
        common = Counter(v for v, _ in sides["-"]) & Counter(v for v, _ in sides["+"])
        before, after = (_unpaired(sides[sign], common.copy(), maximum) for sign in "-+")
        floor = min(v for v, _ in before) if before else min((v for v, _ in sides["-"]), default=0)
        for prior, current in zip_longest(before, after):
            if current is None:
                findings.append(Finding(path, prior[1], "RH-15", f"deleted {key}"))
                continue
            new, line = current
            if prior is None:
                if maximum:
                    invalid = new != 0
                elif path in new_files and not sides["-"]:
                    invalid = new < 0
                else:
                    invalid = new <= 0 or new < floor
                if invalid:
                    findings.append(Finding(path, line, "RH-15", f"added {key}: {new}"))
                continue
            old = prior[0]
            weaker = new > old if maximum else new < old
            if weaker:
                findings.append(Finding(path, line, "RH-15", f"{key}: {old} -> {new}"))
    for i, msg in enumerate(commit_messages, 1):
        if re.search(r"\[(?:skip ci|ci skip)\]", msg, re.I):
            findings.append(Finding("<commit>", i, "RH-14", "skip CI"))
    return Report(
        [f for f in findings if f.rule not in allowed],
        [f for f in findings if f.rule in allowed],
        reason,
    )


def _unpaired(values, common, maximum):
    remaining = []
    for value, line in values:
        if common[value]:
            common[value] -= 1
        else:
            remaining.append((value, line))
    return sorted(remaining, reverse=not maximum)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    p.add_argument("--repo", type=Path, default=Path("."))
    p.add_argument("--base", required=True)
    p.add_argument("--head", default="HEAD")
    p.add_argument("--allow-rule", action="append", default=[])
    p.add_argument("--allow-reason")
    p.add_argument("--json", action="store_true")
    a = p.parse_args(argv)
    try:
        base, head = commit_range(a.repo, a.base, a.head)
        diff = _git(
            a.repo,
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            "-M",
            "-U1000000",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            "--end-of-options",
            base,
            head,
            "--",
        )
        log = _git(a.repo, "log", "--format=%B", "-z", f"{base}..{head}", "--")
        result = scan_diff_for_gate_integrity(
            diff,
            commit_messages=log.split("\0"),
            allow_rules=a.allow_rule,
            allow_reason=a.allow_reason,
        )
    except (OSError, ValueError, SyntaxError, ArithmeticError) as exc:
        print(exc, file=sys.stderr)
        return 2
    if a.json:
        print(json.dumps(result.to_dict()))
    else:
        print("OK" if result.ok else "NEEDS_HUMAN_GATE_REVIEW")
        for f in result.findings + result.waived_findings:
            print(f"{f.file_path}:{f.line} [{f.rule}] {f.detail}")
    return 0 if result.ok else 1


if __name__ == "__main__":
    sys.exit(main())
