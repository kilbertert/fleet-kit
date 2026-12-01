"""无外部依赖的目录前缀与逐段 glob 路径匹配器。"""

from __future__ import annotations

import fnmatch


def path_matches(path: str, pattern: str) -> bool:
    """目录前缀及逐段 glob；`**` 匹配零层或多层，兼容 Python 3.11+。"""
    pattern = pattern.split("#", 1)[0].rstrip("/")
    if not pattern:
        return False
    if path == pattern or path.startswith(pattern + "/"):
        return True

    def _match(parts: list[str], rules: list[str]) -> bool:
        if not rules:
            return not parts
        if rules[0] == "**":
            return _match(parts, rules[1:]) or bool(parts and _match(parts[1:], rules))
        return bool(
            parts and fnmatch.fnmatchcase(parts[0], rules[0]) and _match(parts[1:], rules[1:])
        )

    return _match(path.split("/"), pattern.split("/"))
