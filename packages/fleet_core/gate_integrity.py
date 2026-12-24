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
    r"\b(?:assert(?:True)?!?\s*[\s(]*(?:True|true|[1-9]\d*|(\w+)\s*==\s*\1|"
    r'""|'
    r'\[\s*(?:""|\d+|True|true)(?:\s*,\s*(?:""|\d+|True|true))*\s*,?\s*\]|'
    r'\{\s*(?:""|\d+|True|true)(?:\s*:\s*(?:""|\d+|True|true))?'
    r'(?:\s*,\s*(?:""|\d+|True|true)(?:\s*:\s*(?:""|\d+|True|true))?)*\s*,?\s*\})'
    r"\s*(?:,\s*[^)]*)?[);]*(?:\s*,.*)?$|"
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
    r"""(?:^|[\s,{])["']?(floor)["']?\s*:\s*|"""
    r"""--(floor|max-skipped)(?:=|\s+|["']\s*,\s*))["']?"""
    r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)(?![\w.])"
)
QUOTED = r""""(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'"""
PY_RAW_NOESCAPE = r"""\b[rRbBfFuU]{1,2}(?:"[^"]*"|'[^']*')"""
SHELL = re.compile(QUOTED + r"|(?P<comment>(?<!\S)#.*)")
PY = re.compile(r"""(?P<open>"{3}|'{3})|""" + QUOTED + r"|(?P<comment>#.*)")
PY_RAW_FALLBACK = re.compile(
    r"""(?P<open>"{3}|'{3})|""" + PY_RAW_NOESCAPE + r"|" + QUOTED + r"|(?P<comment>#.*)"
)
C_COMMENT = r"(?P<comment>//.*|/\*)"
JS = re.compile(C_COMMENT + r"|(?P<open>\x60)|" + QUOTED + r"|[{}]|/")
JS_REGEX = re.compile(r"/(?:\\.|[^/\\[]|\[(?:\\.|[^\]\\])*\])+/[a-z]*")
RUST = re.compile(C_COMMENT + r"""|(?P<open>b?r#*")|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])'""")
TEMPLATE = re.compile(r"\\.|\x60|\$\{")
PY_SKIP_IMPORT_START = re.compile(r"\bfrom\s+(?:pytest|unittest)\s+import\s+(.*)$")
VUE_TAG = re.compile(r"<\s*(/?)\s*(template|script|style)\b([^>]*)>", re.I)
VUE_CLOSE_SCRIPT = re.compile(r"<\s*/\s*script\s*>", re.I)
VUE_CLOSE_STYLE = re.compile(r"<\s*/\s*style\s*>", re.I)
VUE_TEMPLATE_TAG = re.compile(r"<\s*(/?)\s*template\b([^>]*)>", re.I)


def _code(text, suffix, stack, *, lexer_override=None):
    """Keep literal contents for command checks but mask them for code checks."""
    js = suffix in JS_FILES
    lexer = lexer_override or (PY if suffix == ".py" else RUST if suffix == ".rs" else JS)
    start_stack = list(stack) if suffix == ".py" and lexer_override is None else None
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
    joined = "".join(code).strip()
    if (
        suffix == ".py"
        and lexer_override is None
        and start_stack is not None
        and not stack
        and re.search(r"""\b[rRbBfFuU]{1,2}["']""", text)
        and (joined.count('"') % 2 or joined.count("'") % 2)
    ):
        alt_stack = list(start_stack)
        alt_code, alt_cmd, alt_pragma, alt_stub = _code(
            text, suffix, alt_stack, lexer_override=PY_RAW_FALLBACK
        )
        if not (alt_code.count('"') % 2 or alt_code.count("'") % 2):
            stack[:] = alt_stack
            return alt_code, alt_cmd, alt_pragma, alt_stub
    return joined, "".join(command), pragma, stub


def _find_real_close_script(text, stack):
    """Find </script> outside JS strings, template literals, regexes, and comments."""
    if not VUE_CLOSE_SCRIPT.search(text):
        return None
    sim = list(stack)
    pos = 0
    while pos < len(text):
        closing = sim[-1] if sim else None
        if closing and closing != "}":
            if closing == "\x60":
                token = TEMPLATE.search(text, pos)
                end = token.end() if token else len(text)
                if token and token[0] == "${":
                    sim.append("}")
                elif token and token[0] == closing:
                    sim.pop()
            else:
                idx = text.find(closing, pos)
                end = len(text) if idx < 0 else idx + len(closing)
                if idx >= 0:
                    sim.pop()
            pos = end
            continue
        token = JS.search(text, pos)
        seg_end = token.start() if token else len(text)
        if close_match := VUE_CLOSE_SCRIPT.search(text, pos, seg_end):
            return close_match
        if not token:
            break
        value = token[0]
        pos = token.end()
        if token["comment"]:
            if value == "/*":
                sim.append("*/")
            continue
        if (
            value == "/"
            and re.search(
                r"(?:^|=>|[=(:,!&|?;\[\{]|\b(?:return|throw|case))\s*$", text[: token.start()]
            )
            and (regex := JS_REGEX.match(text, token.start()))
        ):
            pos = regex.end()
            continue
        if value == "{" and closing == "}":
            sim.append("}")
        elif value == "}" and closing == "}":
            sim.pop()
        elif token["open"]:
            sim.append(value)
    return None


def _vue_code(text, stack, vue_state):
    """Run the JS lexer only inside <script> (or bare snippets without SFC block tags)."""
    section, depth = vue_state
    parts_code, parts_cmd = [], []
    pragma = stub = False
    pos = 0
    while pos < len(text):
        if section == "script":
            close_m = _find_real_close_script(text[pos:], stack)
            if close_m is None:
                c, cmd, p, s = _code(text[pos:], ".vue", stack)
                parts_code.append(c)
                parts_cmd.append(cmd)
                pragma |= p
                stub |= s
                pos = len(text)
            else:
                seg = text[pos : pos + close_m.start()]
                if seg:
                    c, cmd, p, s = _code(seg, ".vue", stack)
                    parts_code.append(c)
                    parts_cmd.append(cmd)
                    pragma |= p
                    stub |= s
                stack.clear()
                section = None
                pos += close_m.end()
        elif section == "template":
            m = VUE_TEMPLATE_TAG.search(text, pos)
            if m is None:
                parts_cmd.append(text[pos:])
                pos = len(text)
            else:
                parts_cmd.append(text[pos : m.start()])
                closing = bool(m[1])
                self_closing = m[2].rstrip().endswith("/")
                if closing:
                    depth = max(0, depth - 1)
                    if depth == 0:
                        section = None
                elif not self_closing:
                    depth += 1
                pos = m.end()
        elif section == "style":
            m = VUE_CLOSE_STYLE.search(text, pos)
            if m is None:
                parts_cmd.append(text[pos:])
                pos = len(text)
            else:
                parts_cmd.append(text[pos : m.start()])
                section = None
                pos = m.end()
        else:
            m = VUE_TAG.search(text, pos)
            if m is None:
                c, cmd, p, s = _code(text[pos:], ".vue", stack)
                parts_code.append(c)
                parts_cmd.append(cmd)
                pragma |= p
                stub |= s
                pos = len(text)
            else:
                seg = text[pos : m.start()]
                if seg:
                    c, cmd, p, s = _code(seg, ".vue", stack)
                    parts_code.append(c)
                    parts_cmd.append(cmd)
                    pragma |= p
                    stub |= s
                closing = bool(m[1])
                tag = m[2].lower()
                self_closing = m[3].rstrip().endswith("/")
                if not closing and not self_closing:
                    if tag == "script":
                        stack.clear()
                        section = "script"
                    elif tag == "template":
                        section = "template"
                        depth = 1
                    elif tag == "style":
                        section = "style"
                pos = m.end()
    vue_state[0], vue_state[1] = section, depth
    return " ".join(p for p in parts_code if p).strip(), "".join(parts_cmd), pragma, stub


def _parse_skip_names(fragment):
    names = set()
    for item in fragment.split(","):
        parts = item.strip().split()
        if not parts:
            continue
        orig = parts[0]
        if orig in {"skip", "xfail", "skipIf", "skipUnless"}:
            names.add(parts[2] if len(parts) == 3 and parts[1] == "as" else orig)
    return names


def _update_skip_imports(code, aliases, pending, side):
    if pending[side]:
        chunk = code.split(")", 1)[0]
        aliases[side].update(_parse_skip_names(chunk))
        if ")" in code:
            pending[side] = False
        return
    if match := PY_SKIP_IMPORT_START.search(code):
        rest = match[1].strip()
        if "(" in rest:
            inside = rest.split("(", 1)[1]
            if ")" in inside:
                aliases[side].update(_parse_skip_names(inside.split(")", 1)[0]))
            else:
                aliases[side].update(_parse_skip_names(inside))
                pending[side] = True
        else:
            aliases[side].update(_parse_skip_names(rest.rstrip("\\")))


def _bracket_delta(code):
    return (code.count("(") + code.count("[") + code.count("{")) - (
        code.count(")") + code.count("]") + code.count("}")
    )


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
    skip_aliases = {"+": set(), "-": set()}
    pending_skip_import = {"+": False, "-": False}
    vue_state = {"+": [None, 0], "-": [None, 0]}
    pending_assert = {"+": None, "-": None}

    def _record_assertion(file_path, sign, line_no, stmt):
        if TRIVIAL.search(stmt):
            if sign == "+":
                findings.append(Finding(file_path, line_no, "RH-13", "weak assertion"))
            return
        removed[file_path, "RH-13", "assertion"].append((sign, line_no))
        if re.search(r"==|!=|<=|>=|assertEquals|assertEqual\(|\.to(?:Be|Equal)\(", stmt):
            removed[file_path, "RH-13", "comparison"].append((sign, line_no))

    def _flush_pending(file_path):
        for side in ("+", "-"):
            item = pending_assert[side]
            if item is not None:
                _record_assertion(file_path, side, item[0], " ".join(item[1]))
                pending_assert[side] = None

    for raw_line in diff_text.split("\n"):
        raw = raw_line.removesuffix("\r")
        if raw.startswith("diff --git "):
            _flush_pending(path)
            positions = {}
            path = old = ""
            skip_aliases = {"+": set(), "-": set()}
            pending_skip_import = {"+": False, "-": False}
            vue_state = {"+": [None, 0], "-": [None, 0]}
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
            _flush_pending(path)
            positions = {"-": int(hunk[1]), "+": int(hunk[2])}
            state = {"+": [], "-": []}
            pending_skip_import = {"+": False, "-": False}
            vue_state = {"+": [None, 0], "-": [None, 0]}
        elif positions and raw and raw[0] in "+- ":
            sign, text = raw[0], raw[1:]
            suffix = Path(path).suffix
            code = text.strip()
            for side in "+-" if sign == " " else sign:
                line = positions[side]
                positions[side] += 1
                if suffix == ".vue":
                    code, command, pragma, stub = _vue_code(text, state[side], vue_state[side])
                elif suffix in CODE:
                    code, command, pragma, stub = _code(text, suffix, state[side])
                if suffix == ".py" and code:
                    _update_skip_imports(code, skip_aliases, pending_skip_import, side)
            if sign == " ":
                _flush_pending(path)
                continue
            is_test = TEST_PATH.search(path)
            if is_test or suffix == ".rs":
                identities = []
                for test in TEST.finditer(code):
                    identities.append(("RH-1", test.group()))
                for key in identities:
                    removed[path, *key].append((sign, line))
                if is_test:
                    pend = pending_assert[sign]
                    cont = code.rstrip().endswith("\\")
                    clean_code = code.rstrip()[:-1].rstrip() if cont else code
                    if pend is not None:
                        if clean_code:
                            pend[1].append(clean_code)
                        pend[2] += _bracket_delta(clean_code)
                        pend[3] = cont
                        if pend[2] <= 0 and not pend[3]:
                            _record_assertion(path, sign, pend[0], " ".join(pend[1]))
                            pending_assert[sign] = None
                    elif ASSERT.search(code):
                        depth = _bracket_delta(clean_code)
                        if depth > 0 or cont:
                            pending_assert[sign] = [line, [clean_code], depth, cont]
                        else:
                            _record_assertion(path, sign, line, clean_code)
                if sign == "+":
                    imported_skip = bool(
                        suffix == ".py"
                        and skip_aliases["+"]
                        and any(
                            re.search(rf"(?<![\w.]){re.escape(name)}\s*\(", code)
                            or re.search(rf"@{re.escape(name)}\b", code)
                            for name in skip_aliases["+"]
                        )
                    )
                    if SKIP.search(code) or imported_skip:
                        findings.append(Finding(path, line, "RH-1", "test disabled or focused"))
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
                key = (match[1] or match[2] or match[3]).replace("-", "_")
                try:
                    value = Decimal(match[4])
                except ArithmeticError as exc:
                    raise ValueError(f"invalid numeric threshold: {match[4]}") from exc
                limits[path, key][sign].append((value, line))
    _flush_pending(path)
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
