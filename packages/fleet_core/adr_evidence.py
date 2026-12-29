"""Automatic ADR evidence is a closed plain-text language, not Markdown lint."""

if __name__ == "__main__" and not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "fleet_core"


import re
import unicodedata
from datetime import date

_HEADER = re.compile(r"---\n(?:date: (\d{4}-\d{2}-\d{2})\n)?status: (accepted|active)\n---\n")
_INLINE = {"Status: Accepted", "Status: Active", "状态：已采纳", "状态：已生效"}
_UNSETTLED = re.compile(
    r"\b(draft|proposed|proposal|wip|pending|withdrawn|superseded|deprecated|retired)\b"
    r"|草稿|草案|提案|拟议|已撤回|已废弃|已废止",
    re.I,
)
_SECTIONS = {
    "## Context": 1,
    "## Decision": 2,
    "## Alternatives considered": 3,
    "## Alternatives": 3,
    "## Consequences": 4,
}
_PUNCTUATION = frozenset(" .,;!?()'\"-，。！？；、（）“”‘’—…")


def _plain(text):
    return text[:1].isalpha() and all(c.isalnum() or c in _PUNCTUATION for c in text)


def _decision_text(raw):
    header = _HEADER.match(raw)
    if header and header[1]:
        try:
            date.fromisoformat(header[1])
        except ValueError:
            return ""
    body = raw[header.end() :] if header else raw
    lines = iter(line for line in body.split("\n") if line)
    title = re.fullmatch(r"# (?:ADR [0-9]{4}: )?(.+)", next(lines, ""))
    if (
        not title
        or not _plain(title[1])
        or _UNSETTLED.search(unicodedata.normalize("NFKC", title[1]))
    ):
        return ""
    if not header:
        status = next(lines, "")
        if status == "---":
            status = next(lines, "")
        if status not in _INLINE:
            return ""

    section = 0
    paragraphs = []
    alternatives = False
    for line in lines:
        if line in _SECTIONS:
            if _SECTIONS[line] <= section:
                return ""
            section = _SECTIONS[line]
            continue
        text = line.removeprefix("- ")
        if not section or not _plain(text):
            return ""
        if section in (2, 3):
            alternatives |= section == 3
            paragraphs.append(text)
    return "\n".join(paragraphs) if alternatives else ""


def _words(raw):
    return re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", raw).casefold())


def new_decision(raw, parents):
    """Require new wording even after renames, reflow, case changes and deletions."""
    words = _words(_decision_text(raw))
    added = {w for w in words if len(w) > 1 and w.isalpha()}
    if not added:
        return False
    flattened = "".join(words)
    for parent in parents:
        old = _words(parent)
        # Pure deletion can create new words in scripts with no word separators.
        characters = iter("".join(old))
        if added.issubset(old) or all(c in characters for c in flattened):
            return False
    return True
