"""跨仓文档自动减债生命周期引擎：写入门禁（check-pr）与全仓 Autovacuum 体检（audit）。

100% 确定性规则，不依赖 LLM，按声明式配置自动适配：
- ADR 编号单调水位线、显式废止对称性、索引一致性（可选）
- llmdoc 路径耦合与漂移告警（可选，无 llmdoc 时自动降级跳过）
- docs/validation 不可达回执 GC（可选）
- 带日期历史文档（如 *-2026-07-16.md）超期失鲜扫描（可选）
- 日落条款、复核周期与删路径幽灵引用检测
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections import deque
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from .config import load_policy, read_blocks
from .matcher import path_matches

ADR_FILENAME_RE = re.compile(r"^(\d{4})-[a-z0-9]+(?:-[a-z0-9]+)*\.md$")
INLINE_STATUS_RE = re.compile(r"^(?:\*\*)?(?:Status|状态)(?:\*\*)?\s*[:：]\s*(.+)$", re.I)
MD_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)]+)\)")
DRAFT_TITLE_RE = re.compile(
    r"^(?:[\[(【（]?\s*(?:draft|proposed|wip|草稿|提案|拟议)\s*[\])】）]?(?:\s*[:：\-—]|\s|$)"
    r"|.*[\[(【（]\s*(?:draft|proposed|wip|草稿|提案|拟议)\s*[\])】）]"
    r"|.*[-—]\s*(?:draft|proposed|wip|草稿|提案|拟议)\s*$)",
    re.I,
)
DATED_FILENAME_RE = re.compile(r"(?:^|[-_])(20\d{2}-\d{2}-\d{2})(?:[-_.]|$)")
MANIFEST_LINE_RE = re.compile(r"^([0-9a-f]{64})  (.+)$")
ARCHIVE_META_FILES = frozenset({"MANIFEST.sha256", "ARCHIVE_LIST.json", "README.md"})

TOMBSTONE_STATUSES = frozenset({"superseded", "deprecated", "withdrawn", "retired", "rejected"})
VALID_FRONTMATTER_STATUSES = frozenset(
    {
        "active",
        "accepted",
        "temporary",
        "draft",
        "proposed",
        "superseded",
        "deprecated",
        "withdrawn",
        "retired",
        "rejected",
    }
)


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(root), *args], text=True)


def try_git(root: Path, *args: str) -> str | None:
    try:
        return subprocess.check_output(
            ["git", "-C", str(root), *args],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except subprocess.CalledProcessError:
        return None


def parse_iso_date(value: Any) -> date | None:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, str):
        raw = value.strip()
        if re.match(r"^\d{4}-\d{2}-\d{2}$", raw):
            try:
                return date.fromisoformat(raw)
            except ValueError:
                return None
    return None


def _parse_md_target(raw_target: str) -> tuple[str, str, str]:
    """Split a Markdown link destination into (href, fragment, trailing_title)."""
    text = raw_target.strip()
    if text.startswith("<"):
        end = text.find(">")
        if end > 0:
            href_full = text[1:end].strip()
            title = text[end + 1 :]
        else:
            href_full = text
            title = ""
    else:
        m = re.match(r"^(\S+)(.*)$", text)
        if not m:
            return "", "", ""
        href_full, title = m.group(1), m.group(2)
    if "#" in href_full:
        path_part, frag = href_full.split("#", 1)
        return path_part, f"#{frag}", title
    return href_full, "", title


def _referenced_adr_numbers(text: str) -> set[str]:
    nums: set[str] = set()
    for m in re.finditer(r"(?<![A-Za-z0-9])(?:ADR[- ]?)?0*(\d{1,4})(?!\d)", text, re.I):
        if re.match(r"-\d{2}-\d{2}", text[m.end() : m.end() + 6]):
            continue
        nums.add(f"{int(m.group(1)):04d}")
    return nums


def _normalize_adr_number(value: Any) -> str | None:
    text = str(value).strip()
    m = re.match(r"^(?:ADR[- ]?)?0*(\d{1,4})$", text, re.I)
    if not m:
        return None
    return f"{int(m.group(1)):04d}"


def _classify_inline_status(raw: str) -> str:
    lower = raw.strip().lower()
    if lower.startswith(("draft", "proposed", "草稿", "提案")):
        return "draft"
    if lower.startswith(("accepted", "active", "已采纳", "已接受", "采纳", "生效")):
        return "active"
    if lower.startswith(("rejected", "已否决", "否决")):
        return "rejected"
    if any(
        k in lower
        for k in (
            "superseded by",
            "已被",
            "已取代",
            "被取代",
            "由 adr-",
            "由 [adr-",
            "由adr-",
        )
    ):
        return "superseded"
    if any(
        k in lower
        for k in ("deprecated", "已废止", "废弃", "已退役", "retired", "已反转", "reversed")
    ):
        return "deprecated"
    if any(k in lower for k in ("withdrawn", "撤回")):
        return "withdrawn"
    if any(k in lower for k in ("temporary", "临时过渡")):
        return "temporary"
    if any(k in lower for k in ("draft", "proposed", "草稿", "提案")):
        return "draft"
    return "active"


_POLICY_KEY = re.compile(
    r"""["']?(?:status|hold|code|supersedes|superseded_by|expires_after|"""
    r"""last_reviewed|review_cycle_days)["']?\s*:"""
)


def _frontmatter(lines):
    # Horizontal rules and site templates aren't necessarily YAML. Never discard policy keys.
    lines = [re.sub(r"""^(\s*)(["'])([\w.-]+)\2\s*:""", r"\1\3:", s) for s in lines]
    try:
        fm = read_blocks("\n".join(lines))
    except ValueError:
        policy = []
        keep = False
        for line in lines:
            if line.lstrip().startswith("{") and _POLICY_KEY.search(line):
                raise ValueError("unsupported inline policy mapping") from None
            if line and not line[0].isspace() and not line.startswith("- "):
                keep = bool(_POLICY_KEY.match(line))
            if not keep and _POLICY_KEY.match(line.lstrip()):
                raise ValueError("ambiguous policy metadata") from None
            if keep:
                policy.append(line)
        fm = read_blocks("\n".join(policy))
    if "status" in fm and (not isinstance(fm["status"], str) or not fm["status"].strip()):
        raise ValueError("invalid status metadata")
    if "hold" in fm and not isinstance(fm["hold"], bool):
        raise ValueError("invalid hold metadata")
    if "code" in fm:
        code = fm["code"]
        if isinstance(code, dict):
            paths = code.get("paths")
            if paths is None:
                paths = []
        elif isinstance(code, list):
            paths = code
        else:
            paths = None
        if not isinstance(paths, list) or not all(isinstance(p, str) and p.strip() for p in paths):
            raise ValueError("invalid code.paths metadata")
    return fm


def parse_doc_metadata(text: str) -> dict[str, Any]:
    """解析可选 YAML frontmatter 与既有中英文状态行；不强迫存量文档改写格式。"""
    clean = text.lstrip("\ufeff")
    lines = clean.splitlines()
    fm: dict[str, Any] = {}
    body_lines = lines
    if lines and lines[0].strip() == "---":
        end_idx = next((i for i, line in enumerate(lines[1:], 1) if line.rstrip() == "---"), None)
        if end_idx is None:
            if any(_POLICY_KEY.match(line.lstrip()) for line in lines[1:]):
                raise ValueError("unterminated policy metadata")
        else:
            fm = _frontmatter(lines[1:end_idx])
            if fm:
                body_lines = lines[end_idx + 1 :]

    title = next(
        (line.strip().lstrip("# ").strip() for line in body_lines if line.startswith("# ")), ""
    )
    inline_status: str | None = None
    for line in body_lines[:30]:
        m = INLINE_STATUS_RE.match(line.strip())
        if m:
            inline_status = m.group(1).strip()
            break

    raw_fm_status = fm.get("status")
    if isinstance(raw_fm_status, str) and raw_fm_status.strip():
        fm_status_norm = raw_fm_status.strip().lower()
        if fm_status_norm in VALID_FRONTMATTER_STATUSES:
            status = (
                "active"
                if fm_status_norm == "accepted"
                else ("draft" if fm_status_norm == "proposed" else fm_status_norm)
            )
        else:
            status = _classify_inline_status(raw_fm_status)
    elif inline_status:
        status = _classify_inline_status(inline_status)
    elif DRAFT_TITLE_RE.search(title):
        status = "draft"
    else:
        status = "active"

    supersedes_raw = fm.get("supersedes") or []
    if isinstance(supersedes_raw, (str, int)):
        supersedes_raw = [supersedes_raw]
    supersedes = [n for item in supersedes_raw if (n := _normalize_adr_number(item)) is not None]
    if len(supersedes) != len(supersedes_raw):
        raise ValueError("invalid supersedes metadata")

    superseded_by_raw = fm.get("superseded_by")
    superseded_by = (
        _normalize_adr_number(superseded_by_raw) if superseded_by_raw is not None else None
    )
    if superseded_by_raw is not None and superseded_by is None:
        raise ValueError("invalid superseded_by metadata")

    expires_after = parse_iso_date(fm.get("expires_after"))
    last_reviewed = parse_iso_date(fm.get("last_reviewed"))
    if (fm.get("expires_after") is not None and expires_after is None) or (
        fm.get("last_reviewed") is not None and last_reviewed is None
    ):
        raise ValueError("invalid lifecycle date")
    review_cycle_days = fm.get("review_cycle_days")
    if review_cycle_days is not None and (
        type(review_cycle_days) is not int or review_cycle_days <= 0
    ):
        raise ValueError("invalid review_cycle_days metadata")

    raw_code = fm.get("code")
    code_paths = (raw_code.get("paths") or []) if isinstance(raw_code, dict) else []
    spec_code_paths = raw_code if isinstance(raw_code, list) else []
    raw_related = fm.get("related")
    related_paths = (
        [p for p in raw_related if isinstance(p, str) and p.strip()]
        if isinstance(raw_related, list)
        else []
    )

    return {
        "has_frontmatter": bool(fm),
        "title": title,
        "status": status,
        "raw_status": str(raw_fm_status or inline_status or ""),
        "supersedes": supersedes,
        "superseded_by": superseded_by,
        "expires_after": expires_after,
        "last_reviewed": last_reviewed,
        "review_cycle_days": review_cycle_days,
        "hold": bool(fm.get("hold", False)),
        "code_paths": code_paths,
        "spec_code_paths": spec_code_paths,
        "related_paths": related_paths,
    }


def _tracked_files(root: Path) -> list[str]:
    out = git(root, "ls-files", "-z")
    return [p for p in out.split("\0") if p and (root / p).is_file()]


def _visible_files(root: Path) -> list[str]:
    out = git(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z")
    return [p for p in out.split("\0") if p and (root / p).is_file()]


def _file_last_commit_date(root: Path, rel_path: str) -> date | None:
    out = try_git(root, "log", "-1", "--format=%cs", "--", rel_path)
    if not out:
        return None
    return parse_iso_date(out.strip())


def _is_in_archive(rel: str, policy: dict[str, Any]) -> bool:
    in_repo_dir = policy["archive"]["in_repo_dir"].rstrip("/")
    return bool(in_repo_dir) and (rel == in_repo_dir or rel.startswith(in_repo_dir + "/"))


def _parse_archive_manifest(
    raw: str, manifest_rel: str
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    entries: dict[str, str] = {}
    errors: list[dict[str, Any]] = []
    for idx, raw_line in enumerate(raw.lstrip("\ufeff").splitlines(), 1):
        line = raw_line.strip("\r")
        if not line:
            continue
        m = MANIFEST_LINE_RE.match(line)
        if not m:
            errors.append(
                {
                    "code": "archive_manifest_invalid",
                    "path": manifest_rel,
                    "message": (
                        f"`{manifest_rel}` 第 {idx} 行格式非法（需为 `<sha256>  <rel_path>`）"
                    ),
                }
            )
            continue
        digest, rel = m.group(1), m.group(2)
        p = Path(rel)
        if (
            p.is_absolute()
            or ".." in p.parts
            or ".git" in p.parts
            or rel in ARCHIVE_META_FILES
            or "\\" in rel
        ):
            errors.append(
                {
                    "code": "archive_manifest_invalid",
                    "path": manifest_rel,
                    "message": f"`{manifest_rel}` 第 {idx} 行路径非法: `{rel}`",
                }
            )
            continue
        if rel in entries:
            errors.append(
                {
                    "code": "archive_manifest_invalid",
                    "path": manifest_rel,
                    "message": f"`{manifest_rel}` 存在重复条目: `{rel}`",
                }
            )
            continue
        entries[rel] = digest
    return entries, errors


def _validate_in_repo_dir(raw_dir: Any) -> tuple[str | None, dict[str, Any] | None]:
    if not isinstance(raw_dir, str) or not raw_dir.strip():
        return None, None
    trimmed = raw_dir.rstrip("/")
    if (
        raw_dir != raw_dir.strip()
        or trimmed.startswith("/")
        or "\\" in trimmed
        or "//" in trimmed
        or not trimmed
    ):
        return None, {
            "code": "archive_manifest_invalid",
            "path": str(raw_dir),
            "message": f"归档目录配置 `in_repo_dir` 非法: `{raw_dir}`",
        }
    parts = trimmed.split("/")
    if any(part in ("", ".", "..", ".git") for part in parts):
        return None, {
            "code": "archive_manifest_invalid",
            "path": trimmed,
            "message": f"归档目录配置 `in_repo_dir` 包含非法路径段: `{raw_dir}`",
        }
    return trimmed, None


def verify_archive_seals(
    root: Path, policy: dict[str, Any], *, base_ref: str | None = None
) -> list[dict[str, Any]]:
    """Verify in-repo archive MANIFEST.sha256 integrity and append-only seal invariants."""
    arch_cfg = policy.get("archive", {})
    if arch_cfg.get("mode") != "in-repo":
        return []
    in_repo_dir, dir_err = _validate_in_repo_dir(arch_cfg.get("in_repo_dir", ""))
    if dir_err is not None:
        return [dir_err]
    if not in_repo_dir:
        return []

    manifest_rel = f"{in_repo_dir}/MANIFEST.sha256"
    base_commit: str | None = None
    baseline_raw: str | None = None
    if base_ref is not None:
        resolved_base = try_git(
            root, "rev-parse", "--verify", "--end-of-options", f"{base_ref}^{{commit}}"
        )
        base_commit = resolved_base.strip() if resolved_base else None
        if not base_commit:
            return [
                {
                    "code": "archive_manifest_invalid",
                    "path": manifest_rel,
                    "message": f"无法解析归档基线引用 `{base_ref}`，拒绝跳过只增不改封印校验",
                }
            ]
        ls_entry = try_git(root, "ls-tree", "-z", base_commit, "--", manifest_rel)
        if ls_entry is None:
            return [
                {
                    "code": "archive_manifest_invalid",
                    "path": manifest_rel,
                    "message": f"无法读取基线 `{base_commit[:8]}` 的归档目录树",
                }
            ]
        if ls_entry:
            baseline_raw = try_git(root, "show", f"{base_commit}:{manifest_rel}")
            if baseline_raw is None:
                return [
                    {
                        "code": "archive_manifest_invalid",
                        "path": manifest_rel,
                        "message": f"无法读取基线 `{base_commit[:8]}` 中的 `{manifest_rel}`",
                    }
                ]

    root_resolved = root.resolve()
    walk = root
    for part in in_repo_dir.split("/"):
        walk = walk / part
        if walk.is_symlink():
            return [
                {
                    "code": "archive_manifest_invalid",
                    "path": in_repo_dir,
                    "message": f"归档路径 `{in_repo_dir}` 包含符号链接分量 `{part}`",
                }
            ]
    archive_root = walk
    if archive_root.exists() and not archive_root.is_dir():
        return [
            {
                "code": "archive_manifest_invalid",
                "path": in_repo_dir,
                "message": f"归档路径 `{in_repo_dir}` 不是目录",
            }
        ]
    if archive_root.exists() and not archive_root.resolve().is_relative_to(root_resolved):
        return [
            {
                "code": "archive_manifest_invalid",
                "path": in_repo_dir,
                "message": f"归档目录 `{in_repo_dir}` 越界离开仓库根目录",
            }
        ]

    errors: list[dict[str, Any]] = []
    payload_files: dict[str, Path] = {}
    if archive_root.is_dir():
        arch_resolved = archive_root.resolve()
        for entry in sorted(archive_root.rglob("*")):
            rel_parts = entry.relative_to(archive_root).parts
            if ".git" in rel_parts:
                continue
            full_rel = f"{in_repo_dir}/{'/'.join(rel_parts)}"
            if entry.is_symlink():
                errors.append(
                    {
                        "code": "archive_manifest_invalid",
                        "path": full_rel,
                        "message": f"归档目录内禁止存在符号链接: `{full_rel}`",
                    }
                )
                continue
            if entry.is_dir():
                continue
            if not entry.is_file():
                errors.append(
                    {
                        "code": "archive_manifest_invalid",
                        "path": full_rel,
                        "message": f"归档目录内禁止存在特殊文件: `{full_rel}`",
                    }
                )
                continue
            if entry.name in ARCHIVE_META_FILES and len(rel_parts) == 1:
                continue
            if not entry.resolve().is_relative_to(arch_resolved):
                errors.append(
                    {
                        "code": "archive_manifest_invalid",
                        "path": full_rel,
                        "message": f"归档文件越界: `{full_rel}`",
                    }
                )
                continue
            payload_files["/".join(rel_parts)] = entry

    manifest_path = archive_root / "MANIFEST.sha256"
    if manifest_path.is_symlink():
        return errors + [
            {
                "code": "archive_manifest_invalid",
                "path": manifest_rel,
                "message": f"归档封印清单 `{manifest_rel}` 不得为符号链接",
            }
        ]

    if not manifest_path.is_file():
        if payload_files:
            errors.append(
                {
                    "code": "archive_manifest_invalid",
                    "path": manifest_rel,
                    "message": f"归档目录 `{in_repo_dir}` 存在已归档文件但缺失 `{manifest_rel}`",
                }
            )
        if baseline_raw is not None and base_commit is not None:
            errors.append(
                {
                    "code": "archive_seal_regression",
                    "path": manifest_rel,
                    "message": (
                        f"既有归档封印清单 `{manifest_rel}` 相对基线 `{base_commit[:8]}` "
                        "被删除（归档封印只增不改）"
                    ),
                }
            )
        return errors

    current_entries, parse_errors = _parse_archive_manifest(
        manifest_path.read_text(encoding="utf-8", errors="replace"), manifest_rel
    )
    errors.extend(parse_errors)

    for rel, path in sorted(payload_files.items()):
        recorded = current_entries.get(rel)
        full_rel = f"{in_repo_dir}/{rel}"
        if recorded is None:
            errors.append(
                {
                    "code": "unsealed_archived_file",
                    "path": full_rel,
                    "message": f"归档文件 `{full_rel}` 未记录在 `{manifest_rel}` 中",
                }
            )
            continue
        actual = hashlib.sha256(path.read_bytes()).hexdigest()
        if actual != recorded:
            errors.append(
                {
                    "code": "archived_file_tampered",
                    "path": full_rel,
                    "message": f"已封存归档文件 `{full_rel}` 哈希不匹配（归档内容严禁修改）",
                }
            )

    for rel in sorted(current_entries):
        if rel not in payload_files:
            errors.append(
                {
                    "code": "missing_archived_file",
                    "path": f"{in_repo_dir}/{rel}",
                    "message": f"`{manifest_rel}` 封印条目 `{in_repo_dir}/{rel}` 在磁盘上缺失",
                }
            )

    if baseline_raw is not None and base_commit is not None:
        base_entries, base_parse_errors = _parse_archive_manifest(baseline_raw, manifest_rel)
        if base_parse_errors:
            errors.append(
                {
                    "code": "archive_manifest_invalid",
                    "path": manifest_rel,
                    "message": (
                        f"基线 `{base_commit[:8]}` 中的 `{manifest_rel}` 格式损坏，"
                        "无法校验只增不改封印"
                    ),
                }
            )
        else:
            for rel, base_sha in sorted(base_entries.items()):
                if current_entries.get(rel) != base_sha:
                    errors.append(
                        {
                            "code": "archive_seal_regression",
                            "path": f"{in_repo_dir}/{rel}",
                            "message": (
                                f"历史归档封印 `{in_repo_dir}/{rel}` 相对基线 `{base_commit[:8]}` "
                                "被修改或删除（归档封印必须严格 append-only）"
                            ),
                        }
                    )

    return errors


def find_broken_adr_links(
    root: Path, rel_paths: list[str], policy: dict[str, Any]
) -> list[dict[str, str]]:
    if not policy["modules"]["adr"]["enabled"]:
        return []
    root_resolved = root.resolve()
    broken: list[dict[str, str]] = []
    for rel in rel_paths:
        if (
            not rel.endswith((".md", ".mdx"))
            or rel.startswith(".sandcastle/logs/")
            or _is_in_archive(rel, policy)
        ):
            continue
        path = root / rel
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for match in MD_LINK_RE.finditer(text):
            target = match.group(1).strip()
            path_part, _, _ = _parse_md_target(target)
            if not path_part or path_part.startswith(
                ("http://", "https://", "file://", "mailto:", "#")
            ):
                continue
            if "adr" in path_part or re.search(r"0\d{3}-", path_part):
                resolved = (path.parent / path_part).resolve()
                if not resolved.is_relative_to(root_resolved) or not resolved.exists():
                    broken.append({"source": rel, "target": target})
    return broken


def _indexed_adr_filenames(root: Path, policy: dict[str, Any]) -> set[str] | None:
    """返回已登记 ADR 文件名；未配置索引或文件不存在时返回 None。"""
    index_rel = policy["modules"]["adr"]["index"]
    if not index_rel:
        return None
    index_path = root / index_rel
    if not index_path.is_file():
        return None
    adr_dir_name = Path(policy["modules"]["adr"]["dir"]).name
    link_re = re.compile(rf"\((?:[^)]*/)?{re.escape(adr_dir_name)}/(\d{{4}}-[a-z0-9-]+\.md)\)")
    return set(link_re.findall(index_path.read_text(encoding="utf-8", errors="ignore")))


def _pattern_exists_in_repo(root: Path, pattern: str) -> bool:
    clean = pattern.split("#", 1)[0].rstrip("/")
    if not clean:
        return False
    if any(ch in clean for ch in ("*", "?", "[")):
        return any(root.glob(clean))
    return (root / clean).exists()


def _changed_files(root: Path, merge_base: str) -> set[str]:
    changed = set(git(root, "diff", "--name-only", "--no-renames", "-z", merge_base).split("\0"))
    changed.update(git(root, "ls-files", "--others", "--exclude-standard", "-z").split("\0"))
    changed.discard("")
    return changed


def _spec_impact_report(root: Path, changed: set[str]) -> list[dict[str, Any]]:
    spec_dir = root / ".spec"
    if not spec_dir.is_dir():
        return []
    affected: list[dict[str, Any]] = []
    for spec_doc in sorted(spec_dir.rglob("spec.md")):
        meta = parse_doc_metadata(spec_doc.read_text(encoding="utf-8", errors="ignore"))
        patterns = [
            p
            for p in (*meta["code_paths"], *meta["spec_code_paths"], *meta["related_paths"])
            if isinstance(p, str) and p.strip()
        ]
        if not patterns:
            continue
        matches = {path for path in changed for pat in patterns if path_matches(path, pat)}
        if matches:
            affected.append(
                {
                    "document": spec_doc.relative_to(root).as_posix(),
                    "changed_sources": sorted(matches),
                }
            )
    return affected


def _llmdoc_impact_report(
    root: Path, llmdoc_dir: Path, merge_base: str, *, strict: bool = True
) -> dict[str, Any]:
    changed = _changed_files(root, merge_base)
    ignore = root / ".llmdocignore"
    patterns_ignore = (
        [
            s.strip()
            for s in ignore.read_text(encoding="utf8").splitlines()
            if s.strip() and not s.lstrip().startswith("#")
        ]
        if ignore.is_file()
        else []
    )
    unmapped = {p for p in changed if not any(path_matches(p, g) for g in patterns_ignore)}
    affected: list[dict[str, Any]] = []
    invalid_docs: list[dict[str, str]] = []
    mdx_files = sorted(llmdoc_dir.rglob("*.mdx")) if llmdoc_dir.is_dir() else []
    if strict and not mdx_files:
        invalid_docs.append(
            {
                "code": "llmdoc_empty",
                "path": llmdoc_dir.relative_to(root).as_posix()
                if llmdoc_dir.is_relative_to(root)
                else str(llmdoc_dir),
                "message": "llmdoc 已启用但目录下无任何 .mdx 映射文档",
            }
        )
    for doc in mdx_files:
        doc_rel = doc.relative_to(root).as_posix()
        try:
            meta = parse_doc_metadata(doc.read_text(encoding="utf-8", errors="ignore"))
        except ValueError as exc:
            invalid_docs.append(
                {
                    "code": "llmdoc_invalid_frontmatter",
                    "path": doc_rel,
                    "message": f"`{doc_rel}` frontmatter 解析失败: {exc}",
                }
            )
            continue
        patterns = [p for p in meta["code_paths"] if isinstance(p, str) and p.strip()]
        if not meta["has_frontmatter"] or not patterns:
            if strict:
                invalid_docs.append(
                    {
                        "code": "llmdoc_invalid_frontmatter",
                        "path": doc_rel,
                        "message": f"`{doc_rel}` 缺少有效 frontmatter 或 `code.paths` 映射",
                    }
                )
            continue
        matches = {path for path in changed for pat in patterns if path_matches(path, pat)}
        if matches:
            unmapped.difference_update(matches)
            affected.append(
                {
                    "document": doc_rel,
                    "changed_sources": sorted(matches),
                }
            )
    return {"affected": affected, "unmapped": sorted(unmapped), "invalid": invalid_docs}


def compute_impact(
    root: Path,
    base: str,
    *,
    config_path: str | Path = "docs/doc-lifecycle.json",
) -> dict[str, Any]:
    """计算相对基线改动所影响的 llmdoc 与 .spec/**/spec.md 文档；llmdoc 损坏时 fail-closed。"""
    policy = load_policy(root, config_path=config_path)
    requested = git(root, "rev-parse", "--verify", "--end-of-options", f"{base}^{{commit}}").strip()
    merge_base = git(root, "merge-base", requested, "HEAD").strip()
    changed = _changed_files(root, merge_base)

    llmdoc_cfg = policy["modules"]["llmdoc"]
    affected: list[dict[str, Any]] = []
    unmapped = set(changed)
    if llmdoc_cfg["enabled"]:
        llmdoc_dir = root / llmdoc_cfg["dir"]
        report = _llmdoc_impact_report(root, llmdoc_dir, merge_base, strict=True)
        if report["invalid"]:
            details = "; ".join(item["message"] for item in report["invalid"])
            raise ValueError(f"llmdoc 映射校验失败: {details}")
        affected = report["affected"]
        unmapped = set(report["unmapped"])

    spec_affected = _spec_impact_report(root, changed)
    for item in spec_affected:
        unmapped.difference_update(item["changed_sources"])

    return {
        "mode": "impact",
        "base_sha": merge_base,
        "head_sha": git(root, "rev-parse", "HEAD").strip(),
        "changed": sorted(changed),
        "affected": affected,
        "spec_affected": spec_affected,
        "unmapped": sorted(unmapped),
    }


def render_impact_markdown(data: dict[str, Any]) -> str:
    lines = ["### 文档影响面分析（`fleet-kit` Doc-GC `impact`）", ""]
    lines.append(f"- **范围**：`{data['base_sha'][:8]}..{data['head_sha'][:8]}`")
    lines.append(f"- **变更文件**：`{len(data['changed'])}`")
    if data["affected"]:
        lines.extend(["", "#### 受影响 `llmdoc` 文档"])
        for item in data["affected"]:
            lines.append(f"- `{item['document']}` ← {', '.join(item['changed_sources'])}")
    if data["spec_affected"]:
        lines.extend(["", "#### 受影响 `.spec` 规格文档"])
        for item in data["spec_affected"]:
            lines.append(f"- `{item['document']}` ← {', '.join(item['changed_sources'])}")
    if data["unmapped"]:
        lines.extend(["", "#### 未映射变更"])
        for path in data["unmapped"]:
            lines.append(f"- `{path}`")
    if not data["affected"] and not data["spec_affected"] and not data["unmapped"]:
        lines.append("- 本次范围内无受影响或未映射变更。")
    return "\n".join(lines) + "\n"


def _llmdoc_drift_report(root: Path, policy: dict[str, Any]) -> list[dict[str, Any]]:
    llmdoc_cfg = policy["modules"]["llmdoc"]
    if not llmdoc_cfg["enabled"]:
        return []
    llmdoc_dir = root / llmdoc_cfg["dir"]
    if not llmdoc_dir.is_dir():
        return []

    drift_threshold = int(policy["thresholds"]["llmdoc_drift_commits"])
    meta_path = llmdoc_dir / "meta.json"
    meta_docs: dict[str, Any] = {}
    if meta_path.is_file():
        loaded = json.loads(meta_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict) and isinstance(loaded.get("documents"), dict):
            meta_docs = loaded["documents"]

    results: list[dict[str, Any]] = []
    for doc in sorted(llmdoc_dir.rglob("*.mdx")):
        rel_full = doc.relative_to(root).as_posix()
        rel_in_llmdoc = doc.relative_to(llmdoc_dir).as_posix()
        metadata = parse_doc_metadata(doc.read_text(encoding="utf-8", errors="ignore"))
        patterns = [p for p in metadata["code_paths"] if isinstance(p, str) and p.strip()]
        missing_paths = sorted(p for p in patterns if not _pattern_exists_in_repo(root, p))

        entry = meta_docs.get(rel_in_llmdoc, {})
        validated_rev = entry.get("validatedRevision") if isinstance(entry, dict) else None
        effective_rev = None
        if (
            validated_rev
            and try_git(root, "cat-file", "-e", f"{validated_rev}^{{commit}}") is not None
        ):
            effective_rev = validated_rev
        else:
            fallback = try_git(root, "log", "-1", "--format=%H", "--", rel_full)
            if fallback and fallback.strip():
                effective_rev = fallback.strip()

        drift_commits = 0
        changed_sources: list[str] = []
        if effective_rev and patterns:
            diff_out = (
                try_git(root, "diff", "--name-only", "--no-renames", "-z", f"{effective_rev}..HEAD")
                or ""
            )
            changed = [p for p in diff_out.split("\0") if p]
            matched = sorted({p for p in changed for pat in patterns if path_matches(p, pat)})
            changed_sources = matched
            if matched:
                log_out = (
                    try_git(root, "log", "--format=%H", f"{effective_rev}..HEAD", "--", *matched)
                    or ""
                )
                drift_commits = len([line for line in log_out.splitlines() if line.strip()])

        if missing_paths or drift_commits >= drift_threshold:
            results.append(
                {
                    "document": rel_full,
                    "validated_revision": validated_rev,
                    "drift_commits": drift_commits,
                    "changed_source_count": len(changed_sources),
                    "missing_code_paths": missing_paths,
                }
            )
    return results


def _collect_gc_root_files(
    root: Path, gc_roots: list[str], active_adr_paths: list[str]
) -> list[str]:
    files: set[str] = set(active_adr_paths)
    tracked = set(_tracked_files(root))
    for entry in gc_roots:
        if entry.endswith("/"):
            for rel in tracked:
                if rel.startswith(entry):
                    files.add(rel)
        elif entry in tracked:
            files.add(entry)
    return sorted(files)


def _reachable_docs_under_prefix(
    root: Path, gc_root_files: list[str], target_prefix: str
) -> set[str]:
    """从 GC Roots 出发，经相对 Markdown 链接与字面引用传递闭包计算目标前缀下的可达文档。"""
    prefix = target_prefix.rstrip("/") + "/"
    reachable: set[str] = set()
    queue: deque[str] = deque()
    root_resolved = root.resolve()

    dir_tail = Path(target_prefix.rstrip("/")).name
    mention_re = re.compile(rf"(?:{re.escape(prefix)}|{re.escape(dir_tail)}/)([A-Za-z0-9._-]+\.md)")

    def _scan(rel_file: str) -> None:
        path = root / rel_file
        if not path.is_file():
            return
        text = path.read_text(encoding="utf-8", errors="ignore")
        for match in MD_LINK_RE.finditer(text):
            target = match.group(1).strip()
            if target.startswith(("http://", "https://", "mailto:", "#")):
                continue
            path_part = target.split("#", 1)[0]
            if not path_part:
                continue
            try:
                rel_target = (
                    (path.parent / path_part).resolve().relative_to(root_resolved).as_posix()
                )
            except ValueError:
                continue
            if (
                rel_target.startswith(prefix)
                and rel_target.endswith(".md")
                and rel_target not in reachable
            ):
                reachable.add(rel_target)
                queue.append(rel_target)
        for fname in mention_re.findall(text):
            rel_target = f"{prefix}{fname}"
            if (root / rel_target).is_file() and rel_target not in reachable:
                reachable.add(rel_target)
                queue.append(rel_target)

    for rel in gc_root_files:
        _scan(rel)
    while queue:
        _scan(queue.popleft())
    return reachable


def check_pr(
    root: Path,
    base: str,
    *,
    config_path: str | Path = "docs/doc-lifecycle.json",
    today: date | None = None,
) -> dict[str, Any]:
    """PR 级写入控制与代码-文档耦合提示。"""
    today = today or datetime.now(UTC).date()
    policy = load_policy(root, config_path=config_path)
    adr_cfg = policy["modules"]["adr"]
    llmdoc_cfg = policy["modules"]["llmdoc"]
    val_cfg = policy["modules"]["validation_receipts"]
    archived_numbers = set(policy.get("archived_adr_numbers", []))

    requested = git(root, "rev-parse", "--verify", "--end-of-options", f"{base}^{{commit}}").strip()
    merge_base = git(root, "merge-base", requested, "HEAD").strip()

    diff_out = git(root, "diff", "--name-status", "-z", merge_base)
    tokens = [t for t in diff_out.split("\0") if t]
    added: list[str] = []
    modified: list[str] = []
    deleted: list[str] = []
    renamed: list[tuple[str, str]] = []
    i = 0
    while i < len(tokens):
        st = tokens[i]
        if st.startswith(("R", "C")):
            old_p, new_p = tokens[i + 1], tokens[i + 2]
            if st.startswith("R"):
                renamed.append((old_p, new_p))
            else:
                added.append(new_p)
            i += 3
        else:
            p = tokens[i + 1]
            if st == "A":
                added.append(p)
            elif st == "D":
                deleted.append(p)
            else:
                modified.append(p)
            i += 2

    untracked = [
        p
        for p in git(root, "ls-files", "--others", "--exclude-standard", "-z").split("\0")
        if p and (root / p).is_file()
    ]
    added_set = set(added) | set(untracked) | {new for _, new in renamed}
    touched_existing = sorted((added_set | set(modified)) - set(deleted))

    errors: list[dict[str, Any]] = []
    advisories: list[dict[str, Any]] = []

    # 1) ADR numbering watermark + archive reuse + duplicate + index checks (if enabled)
    adr_prefix = adr_cfg["dir"] + "/"
    adr_dir = root / adr_cfg["dir"]
    current_adrs_by_num: dict[str, list[str]] = {}
    if adr_cfg["enabled"] and adr_dir.is_dir():
        for p in sorted(adr_dir.glob("*.md")):
            m = ADR_FILENAME_RE.match(p.name)
            if m:
                current_adrs_by_num.setdefault(m.group(1), []).append(p.name)

    indexed_adrs = _indexed_adr_filenames(root, policy) if adr_cfg["enabled"] else None

    if adr_cfg["enabled"]:
        for rel in sorted(added_set):
            if rel.startswith(adr_prefix) and rel.endswith(".md"):
                fname = Path(rel).name
                m = ADR_FILENAME_RE.match(fname)
                if not m:
                    continue
                num = m.group(1)
                if num in archived_numbers:
                    next_num = int(adr_cfg["high_water_mark"]) + 1
                    errors.append(
                        {
                            "code": "reused_archived_adr_number",
                            "path": rel,
                            "message": (
                                f"ADR 编号 {num} 已被历史归档占用，"
                                f"严禁复用；请从水位线 {next_num:04d}+ 顺延分配"
                            ),
                        }
                    )
                if len(current_adrs_by_num.get(num, [])) > 1:
                    errors.append(
                        {
                            "code": "duplicate_adr_number",
                            "path": rel,
                            "message": f"ADR 编号 {num} 冲突: {current_adrs_by_num[num]}",
                        }
                    )

                p = root / rel
                if p.is_file() and indexed_adrs is not None:
                    meta = parse_doc_metadata(p.read_text(encoding="utf-8", errors="ignore"))
                    if (
                        meta["status"] not in TOMBSTONE_STATUSES
                        and meta["status"] != "draft"
                        and fname not in indexed_adrs
                    ):
                        errors.append(
                            {
                                "code": "unindexed_active_adr",
                                "path": rel,
                                "message": f"新增现行 ADR `{fname}` 未登记至 `{adr_cfg['index']}`",
                            }
                        )

    # 2) Explicit repeal symmetry + temporary sunset requirement + overdue touched docs
    for rel in touched_existing:
        if not rel.endswith((".md", ".mdx")) or _is_in_archive(rel, policy):
            continue
        p = root / rel
        if not p.is_file():
            continue
        meta = parse_doc_metadata(p.read_text(encoding="utf-8", errors="ignore"))

        if meta["status"] == "temporary" and meta["expires_after"] is None:
            errors.append(
                {
                    "code": "missing_sunset_date",
                    "path": rel,
                    "message": (
                        "文档声明了 `status: temporary`，"
                        "但缺少合法的日落条款 `expires_after: YYYY-MM-DD`"
                    ),
                }
            )

        if adr_cfg["enabled"] and rel.startswith(adr_prefix) and meta["supersedes"]:
            src_match = ADR_FILENAME_RE.match(p.name)
            src_num = src_match.group(1) if src_match else None
            for target_num in meta["supersedes"]:
                for target_name in current_adrs_by_num.get(target_num, []):
                    target_path = adr_dir / target_name
                    target_meta = parse_doc_metadata(
                        target_path.read_text(encoding="utf-8", errors="ignore")
                    )
                    target_is_superseded = target_meta["status"] == "superseded"
                    links_back = src_num is not None and (
                        target_meta["superseded_by"] == src_num
                        or src_num in _referenced_adr_numbers(target_meta["raw_status"])
                    )
                    if not target_is_superseded or (src_num and not links_back):
                        errors.append(
                            {
                                "code": "missing_explicit_repeal",
                                "path": rel,
                                "target": f"{adr_prefix}{target_name}",
                                "message": (
                                    f"`{p.name}` 声明了 `supersedes: [{target_num}]`，"
                                    f"但未在同一 PR 中将 `{adr_prefix}{target_name}` 标记为 "
                                    f'`status: superseded` 并写明 `superseded_by: "{src_num}"`'
                                ),
                            }
                        )

        if not meta["hold"]:
            if meta["expires_after"] is not None and meta["expires_after"] < today:
                advisories.append(
                    {
                        "code": "sunset_expired",
                        "path": rel,
                        "message": f"临时文档已过日落日期 {meta['expires_after'].isoformat()}",
                    }
                )
            if meta["last_reviewed"] is not None and meta["review_cycle_days"] is not None:
                age = (today - meta["last_reviewed"]).days
                if age > meta["review_cycle_days"]:
                    advisories.append(
                        {
                            "code": "review_overdue",
                            "path": rel,
                            "message": (
                                f"上次复核 {meta['last_reviewed'].isoformat()} 距今 {age} 天"
                                f"（周期 {meta['review_cycle_days']} 天）"
                            ),
                        }
                    )

    # 3) Broken relative ADR links in touched markdown files
    for item in find_broken_adr_links(root, touched_existing, policy):
        errors.append(
            {
                "code": "broken_adr_link",
                "path": item["source"],
                "target": item["target"],
                "message": f"`{item['source']}` 包含不可解析的 ADR 相对链接 `{item['target']}`",
            }
        )

    # 4) Ghost references to deleted or renamed code/script paths
    code_prefixes = tuple(policy["code_prefixes"])
    doc_scan_prefixes = tuple(policy["doc_scan_prefixes"])
    doc_root_files = frozenset(policy["doc_root_files"])
    val_prefix = val_cfg["dir"] + "/"

    gone_sources = sorted(
        {
            p
            for p in (deleted + [old for old, _ in renamed])
            if p.startswith(code_prefixes) and not (root / p).exists()
        }
    )
    if gone_sources:
        visible = _visible_files(root)
        doc_candidates = [
            rel
            for rel in visible
            if rel.endswith((".md", ".mdx"))
            and not _is_in_archive(rel, policy)
            and not rel.startswith((val_prefix, adr_prefix, ".sandcastle/logs/"))
            and (rel in doc_root_files or rel.startswith(doc_scan_prefixes))
        ]
        for rel in doc_candidates:
            content = (root / rel).read_text(encoding="utf-8", errors="ignore")
            hits = [src for src in gone_sources if src in content]
            if hits:
                advisories.append(
                    {
                        "code": "ghost_path_reference",
                        "path": rel,
                        "deleted_sources": hits,
                        "message": f"现役文档仍引用本 PR 已删除/改名的路径: {', '.join(hits)}",
                    }
                )

    # 5) llmdoc impact & missing code.paths advisory (optional, fail-closed when enabled)
    llmdoc_dir = root / llmdoc_cfg["dir"]
    if llmdoc_cfg["enabled"]:
        llmdoc_impact = _llmdoc_impact_report(root, llmdoc_dir, merge_base, strict=True)
        for item in llmdoc_impact["invalid"]:
            errors.append(item)
        if unmapped := llmdoc_impact["unmapped"]:
            advisories.append(
                {
                    "code": "llmdoc_unmapped",
                    "unmapped": unmapped,
                    "message": "未映射变更: " + ", ".join(unmapped),
                }
            )
        if llmdoc_impact and llmdoc_impact.get("affected"):
            affected_count = len(llmdoc_impact["affected"])
            advisories.append(
                {
                    "code": "llmdoc_affected",
                    "affected": llmdoc_impact["affected"],
                    "message": (
                        f"本次改动涉及 {affected_count} 篇 `{llmdoc_cfg['dir']}`"
                        " 文档映射路径，合入前请核对是否需同步更新"
                    ),
                }
            )
        if llmdoc_dir.is_dir():
            for doc in sorted(llmdoc_dir.rglob("*.mdx")):
                try:
                    meta = parse_doc_metadata(doc.read_text(encoding="utf-8", errors="ignore"))
                except ValueError:
                    continue
                missing = sorted(
                    p
                    for p in meta["code_paths"]
                    if isinstance(p, str) and not _pattern_exists_in_repo(root, p)
                )
                if missing:
                    doc_rel = doc.relative_to(root).as_posix()
                    advisories.append(
                        {
                            "code": "llmdoc_missing_code_path",
                            "path": doc_rel,
                            "missing_paths": missing,
                            "message": (
                                f"`{doc_rel}` 的 `code.paths` 引用了不存在的路径: "
                                f"{', '.join(missing)}"
                            ),
                        }
                    )

    # 6) SpexCode .spec/**/spec.md impact advisory (code: / related:)
    spec_affected = _spec_impact_report(root, _changed_files(root, merge_base))
    if spec_affected:
        advisories.append(
            {
                "code": "spec_affected",
                "affected": spec_affected,
                "message": (
                    f"本次改动涉及 {len(spec_affected)} 篇 `.spec` 规格锚点，"
                    "合入前请核对是否需同步更新"
                ),
            }
        )

    # 7) In-repo archive MANIFEST.sha256 integrity & append-only seal check
    errors.extend(verify_archive_seals(root, policy, base_ref=merge_base))

    return {
        "mode": "check-pr",
        "base_sha": merge_base,
        "head_sha": git(root, "rev-parse", "HEAD").strip(),
        "today": today.isoformat(),
        "passed": len(errors) == 0,
        "errors": errors,
        "advisories": advisories,
        "changed_summary": {
            "added": len(added_set),
            "modified": len(modified),
            "deleted": len(deleted),
            "renamed": len(renamed),
        },
    }


def audit_repo(
    root: Path,
    *,
    config_path: str | Path = "docs/doc-lifecycle.json",
    today: date | None = None,
) -> dict[str, Any]:
    """全仓确定性 Autovacuum 体检：墓碑、日落、漂移、GC 不可达回执、超期带日期文档与膨胀水位。"""
    today = today or datetime.now(UTC).date()
    policy = load_policy(root, config_path=config_path)
    thresholds = policy["thresholds"]
    protected = set(policy.get("protected_paths", []))
    adr_cfg = policy["modules"]["adr"]
    val_cfg = policy["modules"]["validation_receipts"]
    dated_cfg = policy["modules"]["dated_docs"]

    tracked = _tracked_files(root)

    # 1) ADR scan (optional)
    active_adr_paths: list[str] = []
    tombstone_adrs_all: list[dict[str, Any]] = []
    tombstone_adrs_ready: list[dict[str, Any]] = []
    unindexed_active_adrs: list[str] = []

    if adr_cfg["enabled"]:
        adr_dir = root / adr_cfg["dir"]
        adr_files = sorted(adr_dir.glob("*.md")) if adr_dir.is_dir() else []
        indexed_adrs = _indexed_adr_filenames(root, policy)
        for p in adr_files:
            rel = p.relative_to(root).as_posix()
            meta = parse_doc_metadata(p.read_text(encoding="utf-8", errors="ignore"))
            if meta["status"] in TOMBSTONE_STATUSES:
                last_dt = _file_last_commit_date(root, rel)
                age_days = (today - last_dt).days if last_dt else 0
                rec = {
                    "path": rel,
                    "status": meta["status"],
                    "title": meta["title"],
                    "last_commit": last_dt.isoformat() if last_dt else None,
                    "age_days": age_days,
                    "hold": meta["hold"],
                }
                tombstone_adrs_all.append(rec)
                if not meta["hold"] and age_days >= int(thresholds["tombstone_cooldown_days"]):
                    tombstone_adrs_ready.append(rec)
            else:
                active_adr_paths.append(rel)
                if (
                    indexed_adrs is not None
                    and meta["status"] != "draft"
                    and p.name not in indexed_adrs
                ):
                    unindexed_active_adrs.append(rel)

    # 2) Universal sunset & review-cycle scan across configured doc prefixes + root files
    doc_scan_prefixes = tuple(policy["doc_scan_prefixes"])
    doc_root_files = frozenset(policy["doc_root_files"])
    expired_docs: list[dict[str, Any]] = []
    stale_reviews: list[dict[str, Any]] = []
    for rel in tracked:
        if (
            not rel.endswith((".md", ".mdx"))
            or rel.startswith(".sandcastle/logs/")
            or _is_in_archive(rel, policy)
            or (rel not in doc_root_files and not rel.startswith(doc_scan_prefixes))
        ):
            continue
        meta = parse_doc_metadata((root / rel).read_text(encoding="utf-8", errors="ignore"))
        if meta["hold"]:
            continue
        if meta["expires_after"] is not None and meta["expires_after"] < today:
            expired_docs.append(
                {
                    "path": rel,
                    "expires_after": meta["expires_after"].isoformat(),
                    "overdue_days": (today - meta["expires_after"]).days,
                    "title": meta["title"],
                }
            )
        if meta["last_reviewed"] is not None and meta["review_cycle_days"] is not None:
            age = (today - meta["last_reviewed"]).days
            if age > meta["review_cycle_days"]:
                stale_reviews.append(
                    {
                        "path": rel,
                        "last_reviewed": meta["last_reviewed"].isoformat(),
                        "review_cycle_days": meta["review_cycle_days"],
                        "age_days": age,
                    }
                )

    # 3) llmdoc drift (optional)
    llmdoc_drift = _llmdoc_drift_report(root, policy)

    # 4) GC reachability for validation receipts (optional)
    gc_root_files = _collect_gc_root_files(root, policy.get("gc_roots", []), active_adr_paths)
    unreachable_receipts_all: list[dict[str, Any]] = []
    unreachable_receipts_ready: list[dict[str, Any]] = []
    if val_cfg["enabled"]:
        val_dir = root / val_cfg["dir"]
        if val_dir.is_dir():
            reachable_receipts = _reachable_docs_under_prefix(root, gc_root_files, val_cfg["dir"])
            for p in sorted(val_dir.glob("*.md")):
                rel = p.relative_to(root).as_posix()
                if rel in protected or rel in reachable_receipts:
                    continue
                meta = parse_doc_metadata(p.read_text(encoding="utf-8", errors="ignore"))
                if meta["hold"]:
                    continue
                last_dt = _file_last_commit_date(root, rel)
                age_days = (today - last_dt).days if last_dt else 0
                rec = {
                    "path": rel,
                    "last_commit": last_dt.isoformat() if last_dt else None,
                    "age_days": age_days,
                }
                unreachable_receipts_all.append(rec)
                if age_days >= int(thresholds["unreachable_receipt_cooldown_days"]):
                    unreachable_receipts_ready.append(rec)

    # 5) Stale dated docs (optional — ideal for repos without ADR/llmdoc)
    stale_dated_docs: list[dict[str, Any]] = []
    if dated_cfg["enabled"]:
        dated_prefixes = tuple(dated_cfg["paths"])
        stale_days = int(dated_cfg["stale_days"])
        for rel in tracked:
            if (
                not rel.endswith((".md", ".mdx"))
                or rel in protected
                or _is_in_archive(rel, policy)
                or not rel.startswith(dated_prefixes)
            ):
                continue
            fname = Path(rel).name
            m = DATED_FILENAME_RE.search(fname)
            if not m:
                continue
            doc_date = parse_iso_date(m.group(1))
            if doc_date is None:
                continue
            meta = parse_doc_metadata((root / rel).read_text(encoding="utf-8", errors="ignore"))
            if meta["hold"]:
                continue
            last_dt = _file_last_commit_date(root, rel) or doc_date
            effective_dt = max(doc_date, last_dt)
            age_days = (today - effective_dt).days
            if age_days >= stale_days:
                stale_dated_docs.append(
                    {
                        "path": rel,
                        "filename_date": doc_date.isoformat(),
                        "last_commit": last_dt.isoformat() if last_dt else None,
                        "age_days": age_days,
                        "title": meta["title"],
                    }
                )

    broken_adr_links = find_broken_adr_links(root, tracked, policy)
    archive_seal_errors = verify_archive_seals(root, policy)

    bloat_reasons: list[str] = []
    if adr_cfg["enabled"] and len(tombstone_adrs_ready) >= int(thresholds["bloat_tombstone_adrs"]):
        bloat_reasons.append(
            f"墓碑 ADR 冷静期满数 ({len(tombstone_adrs_ready)})"
            f" >= 阈值 ({thresholds['bloat_tombstone_adrs']})"
        )
    if adr_cfg["enabled"] and len(active_adr_paths) >= int(thresholds["bloat_active_adrs"]):
        bloat_reasons.append(
            f"主仓现行 ADR 总数 ({len(active_adr_paths)})"
            f" >= 阈值 ({thresholds['bloat_active_adrs']})"
        )
    if val_cfg["enabled"] and len(unreachable_receipts_ready) >= int(
        thresholds["bloat_unreachable_receipts"]
    ):
        bloat_reasons.append(
            f"GC 不可达旧回执数 ({len(unreachable_receipts_ready)})"
            f" >= 阈值 ({thresholds['bloat_unreachable_receipts']})"
        )
    if dated_cfg["enabled"] and len(stale_dated_docs) >= int(thresholds["bloat_stale_dated_docs"]):
        bloat_reasons.append(
            f"超期带日期文档数 ({len(stale_dated_docs)})"
            f" >= 阈值 ({thresholds['bloat_stale_dated_docs']})"
        )
    if expired_docs:
        bloat_reasons.append(f"存在 {len(expired_docs)} 份已过日落期（expires_after）的临时文档")

    archive_candidates = sorted(
        {item["path"] for item in tombstone_adrs_ready}
        | {item["path"] for item in unreachable_receipts_ready}
        | {item["path"] for item in stale_dated_docs}
    )
    has_actionable_findings = bool(
        bloat_reasons
        or tombstone_adrs_ready
        or expired_docs
        or stale_reviews
        or llmdoc_drift
        or unreachable_receipts_ready
        or stale_dated_docs
        or broken_adr_links
        or unindexed_active_adrs
        or archive_seal_errors
    )

    return {
        "mode": "audit",
        "head_sha": git(root, "rev-parse", "HEAD").strip(),
        "today": today.isoformat(),
        "modules": {
            "adr": adr_cfg["enabled"],
            "llmdoc": policy["modules"]["llmdoc"]["enabled"],
            "validation_receipts": val_cfg["enabled"],
            "dated_docs": dated_cfg["enabled"],
        },
        "archive_mode": policy["archive"]["mode"],
        "counts": {
            "active_adrs": len(active_adr_paths),
            "tombstone_adrs_total": len(tombstone_adrs_all),
            "tombstone_adrs_ready": len(tombstone_adrs_ready),
            "expired_docs": len(expired_docs),
            "stale_reviews": len(stale_reviews),
            "llmdoc_drift": len(llmdoc_drift),
            "unreachable_receipts_total": len(unreachable_receipts_all),
            "unreachable_receipts_ready": len(unreachable_receipts_ready),
            "stale_dated_docs": len(stale_dated_docs),
            "broken_adr_links": len(broken_adr_links),
            "unindexed_active_adrs": len(unindexed_active_adrs),
            "archive_seal_errors": len(archive_seal_errors),
        },
        "needs_compaction": bool(bloat_reasons),
        "has_actionable_findings": has_actionable_findings,
        "bloat_reasons": bloat_reasons,
        "tombstone_adrs_ready": tombstone_adrs_ready,
        "expired_docs": expired_docs,
        "stale_reviews": stale_reviews,
        "llmdoc_drift": llmdoc_drift,
        "unreachable_receipts_ready": unreachable_receipts_ready,
        "stale_dated_docs": stale_dated_docs,
        "broken_adr_links": broken_adr_links,
        "unindexed_active_adrs": unindexed_active_adrs,
        "archive_seal_errors": archive_seal_errors,
        "archive_candidates": archive_candidates,
    }


def render_pr_markdown(data: dict[str, Any]) -> str:
    lines = ["### 文档生命周期检查（`fleet-kit` Doc-GC `check-pr`）", ""]
    status_label = "通过" if data["passed"] else "存在阻断错误"
    lines.append(
        f"- **结果**：{status_label}（阻断项 `{len(data['errors'])}`"
        f"，提醒项 `{len(data['advisories'])}`）"
    )
    lines.append(f"- **范围**：`{data['base_sha'][:8]}..{data['head_sha'][:8]}`")
    if data["errors"]:
        lines.extend(["", "#### 阻断项（须在合入前修复）"])
        for err in data["errors"]:
            lines.append(f"- `{err['code']}` — {err['message']}")
    if data["advisories"]:
        lines.extend(["", "#### 失鲜与耦合提醒（非阻断）"])
        for adv in data["advisories"]:
            lines.append(f"- `{adv['code']}` — {adv['message']}")
    if not data["errors"] and not data["advisories"]:
        lines.append("- 本次改动未发现文档门禁问题或代码-文档失鲜提醒。")
    return "\n".join(lines) + "\n"


def render_audit_markdown(data: dict[str, Any]) -> str:
    c = data["counts"]
    mods = data["modules"]
    lines = [
        "<!-- fleet-doc-lifecycle-ledger -->",
        f"## 文档 Autovacuum 周期体检报告（{data['today']}）",
        "",
        f"- **扫描修订**：`{data['head_sha'][:8]}`",
        f"- **归档模式**：`{data['archive_mode']}`",
        f"- **是否触发压实阈值**：`{'是' if data['needs_compaction'] else '否'}`",
        "",
        "| 指标 | 当前数量 |",
        "|---|---|",
    ]
    if mods["adr"]:
        lines.append(f"| 主仓现行 ADR | {c['active_adrs']} |")
        lines.append(
            f"| 墓碑 ADR（已过冷静期 / 全部） | {c['tombstone_adrs_ready']}"
            f" / {c['tombstone_adrs_total']} |"
        )
        lines.append(
            f"| ADR 相对断链 / 未入索引现行 ADR | {c['broken_adr_links']}"
            f" / {c['unindexed_active_adrs']} |"
        )
    lines.append(f"| 日落到期临时文档 | {c['expired_docs']} |")
    lines.append(f"| 复核超期文档 | {c['stale_reviews']} |")
    if mods["llmdoc"]:
        lines.append(f"| `llmdoc` 强漂移/断路径文档 | {c['llmdoc_drift']} |")
    if mods["validation_receipts"]:
        lines.append(
            f"| GC 不可达旧回执（已过冷静期 / 全部） | "
            f"{c['unreachable_receipts_ready']} / {c['unreachable_receipts_total']} |"
        )
    if mods["dated_docs"]:
        lines.append(f"| 超期带日期文档 | {c['stale_dated_docs']} |")
    if c.get("archive_seal_errors"):
        lines.append(f"| 归档封印异常 | {c['archive_seal_errors']} |")

    if data["bloat_reasons"]:
        lines.extend(["", "### 触发压实阈值的原因"])
        for r in data["bloat_reasons"]:
            lines.append(f"- {r}")

    if data["tombstone_adrs_ready"]:
        lines.extend(["", "### 可归档墓碑 ADR（冷静期满）"])
        for item in data["tombstone_adrs_ready"]:
            lines.append(f"- `{item['path']}`（`{item['status']}`，已静置 {item['age_days']} 天）")

    if data["expired_docs"]:
        lines.extend(["", "### 已过日落期（`expires_after`）的临时文档"])
        for item in data["expired_docs"]:
            lines.append(
                f"- `{item['path']}`（到期日 {item['expires_after']}"
                f"，超期 {item['overdue_days']} 天）"
            )

    if data["stale_reviews"]:
        lines.extend(["", "### 复核超期文档（`last_reviewed`）"])
        for item in data["stale_reviews"]:
            lines.append(
                f"- `{item['path']}`（上次复核 {item['last_reviewed']}"
                f"，距今 {item['age_days']} 天 / 周期 {item['review_cycle_days']} 天）"
            )

    if data["llmdoc_drift"]:
        lines.extend(["", "### `llmdoc` 漂移 / `code.paths` 缺失告警"])
        for item in data["llmdoc_drift"]:
            extra = (
                f"，缺失路径：{', '.join(f'`{p}`' for p in item['missing_code_paths'])}"
                if item["missing_code_paths"]
                else ""
            )
            lines.append(
                f"- `{item['document']}`（关联提交漂移 {item['drift_commits']} 次{extra}）"
            )

    if data["unreachable_receipts_ready"]:
        lines.extend(["", "### GC 不可达旧验收回执（冷静期满）"])
        for item in data["unreachable_receipts_ready"][:50]:
            lines.append(f"- `{item['path']}`（已静置 {item['age_days']} 天）")
        if len(data["unreachable_receipts_ready"]) > 50:
            lines.append(
                f"- … 其余 {len(data['unreachable_receipts_ready']) - 50}"
                " 份请通过 `--format json` 查看"
            )

    if data["stale_dated_docs"]:
        lines.extend(["", "### 超期带日期文档候选"])
        for item in data["stale_dated_docs"][:50]:
            lines.append(
                f"- `{item['path']}`（文档日期 {item['filename_date']}"
                f"，已静置 {item['age_days']} 天）"
            )

    if data["broken_adr_links"]:
        lines.extend(["", "### 全仓 ADR 断链"])
        for item in data["broken_adr_links"]:
            lines.append(f"- `{item['source']}` → `{item['target']}`")

    if data["unindexed_active_adrs"]:
        lines.extend(["", "### 未收录至 ADR 索引的现行 ADR"])
        for p in data["unindexed_active_adrs"]:
            lines.append(f"- `{p}`")

    if data.get("archive_seal_errors"):
        lines.extend(["", "### 归档封印异常（`MANIFEST.sha256`）"])
        for item in data["archive_seal_errors"]:
            lines.append(f"- `{item['code']}` — {item['message']}")

    if data["archive_candidates"]:
        lines.extend(
            [
                "",
                "### 建议的一键归档操作（经人工复核后执行）",
                "```bash",
                "cat <<'EOF' > /tmp/doc-archive-candidates.txt",
                *data["archive_candidates"],
                "EOF",
                'uvx --from "git+https://github.com/kilbertert/fleet-kit.git@v1#subdirectory=packages/doc-gc"'
                " doc-gc archive \\",
                "  --paths-file /tmp/doc-archive-candidates.txt"
                ' --reason "周期性文档减债归档" --dry-run',
                "```",
            ]
        )
    return "\n".join(lines) + "\n"
