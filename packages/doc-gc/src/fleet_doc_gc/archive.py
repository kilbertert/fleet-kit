"""跨仓一键文档冷归档引擎：支持独立归档仓（external-repo）与本仓归档目录（in-repo）双模式。

默认执行只读 `--dry-run`；仅在显式传入 `--apply` 时写入归档目标并更新当前工作树。
先验证 SHA-256 与代码硬引用安全门禁，再删旧、改链、同步索引与策略水位线。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

from .config import load_policy, save_policy_updates
from .lifecycle import _parse_md_target, find_broken_adr_links, git, parse_doc_metadata

MD_LINK_RE = re.compile(r"(\[[^\]]*\])\(([^)]+)\)")


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _safe_path(root: Path, rel: str | Path) -> Path:
    root_resolved = root.resolve()
    path = root_resolved / rel
    resolved = path.resolve()
    if (
        resolved != path
        or not resolved.is_relative_to(root_resolved)
        or path == root_resolved
        or ".git" in path.relative_to(root_resolved).parts
    ):
        raise ValueError(f"unsafe archive path: {rel}")
    return path


def _normalize_candidates(paths: list[str]) -> list[str]:
    cleaned: set[str] = set()
    for item in paths:
        norm = item.strip()
        if not norm or norm.startswith("#"):
            continue
        path = Path(norm)
        if path.is_absolute() or ".." in path.parts or ".git" in path.parts:
            raise ValueError(f"unsafe archive candidate: {norm}")
        cleaned.add(path.as_posix())
    return sorted(cleaned)


def _find_code_hard_references(
    root: Path, candidates: list[str], policy: dict[str, Any]
) -> dict[str, list[str]]:
    code_prefixes = tuple(policy["code_prefixes"])
    adr_prefix = policy["modules"]["adr"]["dir"] + "/"
    tracked = [p for p in git(root, "ls-files", "-z").split("\0") if p and (root / p).is_file()]
    code_files = [
        p for p in tracked if p.startswith(code_prefixes) and not p.startswith(".sandcastle/logs/")
    ]
    needles: dict[str, list[str]] = {}
    for cand in candidates:
        tokens = [cand]
        if cand.startswith(adr_prefix):
            tokens.append(Path(cand).name)
        needles[cand] = tokens

    hits: dict[str, list[str]] = {}
    for cf in code_files:
        text = (root / cf).read_text(encoding="utf-8", errors="ignore")
        for cand, tokens in needles.items():
            if any(tok in text for tok in tokens):
                hits.setdefault(cand, []).append(cf)
    return hits


def validate_candidates(root: Path, raw_paths: list[str], policy: dict[str, Any]) -> list[str]:
    """Fail-Closed 候选归档清单校验：拦截受保护路径、归档目录内路径、Legal Hold 与代码硬依赖。"""
    candidates = _normalize_candidates(raw_paths)
    if not candidates:
        raise ValueError("归档候选清单为空")

    protected = set(policy.get("protected_paths", []))
    allowed_prefixes = tuple(policy["doc_scan_prefixes"])
    in_repo_dir = policy["archive"]["in_repo_dir"].rstrip("/")
    errors: list[str] = []

    root_resolved = root.resolve()
    for rel in candidates:
        if not rel.startswith(allowed_prefixes):
            errors.append(f"拒绝归档文档目录之外的路径: {rel}")
            continue
        if in_repo_dir and (rel == in_repo_dir or rel.startswith(in_repo_dir + "/")):
            errors.append(f"路径已位于归档目录中: {rel}")
            continue
        if rel in protected:
            errors.append(f"拒绝归档受保护路径: {rel}")
            continue
        full = root_resolved / rel
        if full.resolve() != full or not full.is_file():
            errors.append(f"候选文件不存在: {rel}")
            continue
        meta = parse_doc_metadata(full.read_text(encoding="utf-8", errors="ignore"))
        if meta["hold"]:
            errors.append(f"文件声明了 hold: true（Legal Hold），禁止归档: {rel}")

    if errors:
        raise ValueError("候选校验失败:\n- " + "\n- ".join(errors))

    code_refs = _find_code_hard_references(root, candidates, policy)
    if code_refs:
        details = [f"{cand} <- {', '.join(refs)}" for cand, refs in sorted(code_refs.items())]
        raise ValueError("候选文件仍被代码/测试硬引用，拒绝归档:\n- " + "\n- ".join(details))

    return candidates


def _adr_path_regex(policy: dict[str, Any]) -> re.Pattern[str]:
    adr_dir = re.escape(policy["modules"]["adr"]["dir"].rstrip("/"))
    return re.compile(rf"^{adr_dir}/(\d{{4}})-[a-z0-9]+(?:-[a-z0-9]+)*\.md$")


def _find_link_rewrite_targets(
    root: Path, candidate_set: set[str], policy: dict[str, Any]
) -> list[str]:
    tracked = [p for p in git(root, "ls-files", "-z").split("\0") if p and (root / p).is_file()]
    adr_prefix = policy["modules"]["adr"]["dir"] + "/"
    adr_index = policy["modules"]["adr"]["index"]
    val_prefix = policy["modules"]["validation_receipts"]["dir"] + "/"
    in_repo_dir = policy["archive"]["in_repo_dir"].rstrip("/")
    adr_names = {Path(c).name for c in candidate_set if c.startswith(adr_prefix)}
    backtick_re = re.compile(rf"`{re.escape(adr_prefix)}(\d{{4}}-[a-z0-9-]+\.md)`")
    affected: list[str] = []
    root_resolved = root.resolve()

    for rel in tracked:
        if (
            rel in candidate_set
            or not rel.endswith((".md", ".mdx"))
            or rel.startswith(".sandcastle/logs/")
            or (in_repo_dir and rel.startswith(in_repo_dir + "/"))
        ):
            continue
        if adr_index and rel == adr_index:
            continue
        path = _safe_path(root, rel)
        text = path.read_text(encoding="utf-8", errors="ignore")
        needs = False
        for m in MD_LINK_RE.finditer(text):
            path_part, _, _ = _parse_md_target(m.group(2))
            if not path_part or path_part.startswith(
                ("http://", "https://", "file://", "mailto:", "#")
            ):
                continue
            try:
                resolved = (path.parent / path_part).resolve().relative_to(root_resolved).as_posix()
            except ValueError:
                continue
            if resolved in candidate_set:
                needs = True
                break
        if not needs and adr_names and not rel.startswith(val_prefix):
            for m in backtick_re.finditer(text):
                if m.group(1) in adr_names:
                    needs = True
                    break
        if needs:
            affected.append(rel)
    return sorted(affected)


def plan_archive(
    root: Path,
    raw_paths: list[str],
    *,
    config_path: str | Path = "docs/doc-lifecycle.json",
) -> dict[str, Any]:
    """只读预演：返回归档候选、目标后端、体积、受影响改链文件及待冻结 ADR 编号。"""
    policy = load_policy(root, config_path=config_path)
    candidates = validate_candidates(root, raw_paths, policy)
    candidate_set = set(candidates)
    total_bytes = sum((root / rel).stat().st_size for rel in candidates)
    adr_re = _adr_path_regex(policy)
    adr_numbers = sorted(m.group(1) for rel in candidates if (m := adr_re.match(rel)) is not None)
    link_files = _find_link_rewrite_targets(root, candidate_set, policy)
    arch_cfg = policy["archive"]
    target = (
        arch_cfg["external_repo"]
        if arch_cfg["mode"] == "external-repo"
        else arch_cfg["in_repo_dir"]
    )
    return {
        "mode": "dry-run",
        "archive_mode": arch_cfg["mode"],
        "archive_target": target,
        "candidate_count": len(candidates),
        "total_bytes": total_bytes,
        "candidates": candidates,
        "adr_numbers_to_freeze": adr_numbers,
        "files_to_relink": link_files,
    }


def _rewrite_links(
    root: Path,
    candidate_to_dest: dict[str, str],
    policy: dict[str, Any],
    *,
    is_external_url: bool,
) -> list[str]:
    adr_prefix = policy["modules"]["adr"]["dir"] + "/"
    adr_index = policy["modules"]["adr"]["index"]
    val_prefix = policy["modules"]["validation_receipts"]["dir"] + "/"
    in_repo_dir = policy["archive"]["in_repo_dir"].rstrip("/")
    adr_names = {
        Path(c).name: dest for c, dest in candidate_to_dest.items() if c.startswith(adr_prefix)
    }
    backtick_re = re.compile(rf"`{re.escape(adr_prefix)}(\d{{4}}-[a-z0-9-]+\.md)`")

    tracked = [p for p in git(root, "ls-files", "-z").split("\0") if p and (root / p).is_file()]
    root_resolved = root.resolve()
    changed_files: list[str] = []

    for rel in tracked:
        if (
            rel in candidate_to_dest
            or not rel.endswith((".md", ".mdx"))
            or rel.startswith(".sandcastle/logs/")
            or (in_repo_dir and rel.startswith(in_repo_dir + "/"))
        ):
            continue
        if adr_index and rel == adr_index:
            continue
        path = _safe_path(root, rel)
        orig = path.read_text(encoding="utf-8")

        def repl_link(match: re.Match[str], src_path: Path = path) -> str:
            label, raw_target = match.group(1), match.group(2).strip()
            wrapped = raw_target.startswith("<") and ">" in raw_target
            path_part, frag, title = _parse_md_target(raw_target)
            if not path_part or path_part.startswith(
                ("http://", "https://", "file://", "mailto:", "#")
            ):
                return match.group(0)
            try:
                resolved = (
                    (src_path.parent / path_part).resolve().relative_to(root_resolved).as_posix()
                )
            except ValueError:
                return match.group(0)
            if resolved in candidate_to_dest:
                dest = candidate_to_dest[resolved]
                rel_href = Path(os.path.relpath(root / dest, start=src_path.parent)).as_posix()
                href = f"{dest}{frag}" if is_external_url else f"{rel_href}{frag}"
                formatted = f"<{href}>" if wrapped else href
                return f"{label}({formatted}{title})"
            return match.group(0)

        updated = MD_LINK_RE.sub(repl_link, orig)
        if adr_names and not rel.startswith(val_prefix):

            def repl_tick(match: re.Match[str], src_path: Path = path) -> str:
                fname = match.group(1)
                if fname in adr_names:
                    dest = adr_names[fname]
                    if is_external_url:
                        return f"[ADR-{fname[:4]}（归档）]({dest})"
                    rel_href = Path(os.path.relpath(root / dest, start=src_path.parent)).as_posix()
                    return f"[ADR-{fname[:4]}（归档）]({rel_href})"
                return match.group(0)

            updated = backtick_re.sub(repl_tick, updated)

        if updated != orig:
            path.write_text(updated, encoding="utf-8")
            changed_files.append(rel)

    return sorted(changed_files)


def _sync_adr_index(root: Path, archived_adr_filenames: set[str], policy: dict[str, Any]) -> bool:
    index_rel = policy["modules"]["adr"]["index"]
    if not index_rel or not archived_adr_filenames:
        return False
    index_path = _safe_path(root, index_rel)
    if not index_path.is_file():
        return False
    adr_dir = root / policy["modules"]["adr"]["dir"]
    adr_dir_name = adr_dir.name
    orig_lines = index_path.read_text(encoding="utf-8").splitlines()
    kept_lines = [
        line
        for line in orig_lines
        if not any(f"({adr_dir_name}/{fname})" in line for fname in archived_adr_filenames)
    ]
    remaining_adrs = len(list(adr_dir.glob("*.md"))) if adr_dir.is_dir() else 0
    updated = "\n".join(kept_lines) + "\n"
    updated = re.sub(
        r"当前生效的 \d+ 份核心架构决策",
        f"当前生效的 {remaining_adrs} 份核心架构决策",
        updated,
        count=1,
    )
    if updated != "\n".join(orig_lines) + "\n":
        index_path.write_text(updated, encoding="utf-8")
        return True
    return False


def _web_url(remote, *, origin=False):
    if re.match(r"^[A-Za-z]:[\\/]", remote):
        return None
    if match := re.fullmatch(r"(?:[^@/]+@)?([^/:]+):([^/].*)", remote):
        remote = f"ssh://{match[1]}/{match[2]}"
    parsed = urlsplit(remote)
    if not parsed.hostname:
        return None
    if not origin and (
        parsed.password is not None or (parsed.username and parsed.scheme != "ssh") or parsed.query
    ):
        raise ValueError("use a credential helper for the archive remote")
    host = parsed.hostname
    if ":" in host:
        host = f"[{host}]"
    if parsed.port and parsed.scheme != "ssh":
        host += f":{parsed.port}"
    return urlunsplit(("https", host, parsed.path.rstrip("/").removesuffix(".git"), "", ""))


def _permalink_prefix(remote, sha):
    url = _web_url(remote)
    if not url:
        return f"{Path(remote).resolve().as_uri()}#{sha}"
    separator = "/blob/" if urlsplit(url).hostname == "github.com" else "/-/blob/"
    return url + separator + sha


def _rebuild_manifest(base_dir: Path, scan_root: Path) -> tuple[int, int]:
    all_files = sorted(
        p.relative_to(base_dir).as_posix()
        for p in scan_root.rglob("*")
        if ".git" not in p.relative_to(scan_root).parts
        if p.is_file()
        and not (
            len(p.relative_to(base_dir).parts) == 1
            and p.name in {"MANIFEST.sha256", "ARCHIVE_LIST.json", "README.md"}
        )
    )
    manifest_lines: list[str] = []
    total_bytes = 0
    for rel in all_files:
        raw = _safe_path(base_dir, rel).read_bytes()
        total_bytes += len(raw)
        manifest_lines.append(f"{_sha256_bytes(raw)}  {rel}")
    _safe_path(base_dir, "MANIFEST.sha256").write_text(
        "\n".join(manifest_lines) + "\n", encoding="utf-8"
    )
    contents = _safe_path(base_dir, "MANIFEST.sha256").read_text(encoding="utf8")
    if contents.splitlines() != manifest_lines or not manifest_lines:
        raise ValueError("invalid archive manifest")
    for line in manifest_lines:
        expected, rel = line.split("  ", 1)
        if _sha256_bytes(_safe_path(base_dir, rel).read_bytes()) != expected:
            raise ValueError(f"archive integrity failure: {rel}")
    return len(all_files), total_bytes


def apply_archive(
    root: Path,
    raw_paths: list[str],
    *,
    reason: str,
    config_path: str | Path = "docs/doc-lifecycle.json",
    archive_repo_url: str | None = None,
    batch_label: str | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    """执行先存后删冷归档（支持 external-repo 与 in-repo 双模式）。"""
    root = root.resolve()
    today = today or datetime.now(UTC).date()
    policy = load_policy(root, config_path=config_path)
    candidates = validate_candidates(root, raw_paths, policy)
    candidate_set = set(candidates)

    source_sha = git(root, "rev-parse", "HEAD").strip()
    arch_cfg = policy["archive"]
    label = batch_label or f"doc-gc-{today.isoformat()}"
    if label in {".", ".."} or Path(label).name != label:
        raise ValueError("batch label must be a single directory name")

    batch_records: list[dict[str, Any]] = []
    batch_bytes = 0
    archive_sha: str | None = None

    if arch_cfg["mode"] == "external-repo":
        archive_repo = arch_cfg["external_repo"]
        remote_url = archive_repo_url or archive_repo
        if not archive_repo_url and not _web_url(remote_url) and not Path(remote_url).is_absolute():
            origin = subprocess.run(
                ["git", "remote", "get-url", "origin"],
                cwd=root,
                capture_output=True,
                text=True,
                check=False,
            )
            web = _web_url(origin.stdout.strip(), origin=True) if origin.returncode == 0 else None
            host = urlsplit(web).netloc if web else "github.com"
            remote_url = urlunsplit(("https", host, f"/{archive_repo}.git", "", ""))
        _web_url(remote_url)

        with tempfile.TemporaryDirectory() as tmpdir:
            arch = Path(tmpdir) / "archive"
            subprocess.run(
                ["git", "clone", "--", remote_url, str(arch)],
                check=True,
                capture_output=True,
                text=True,
            )

            for rel in candidates:
                src = root / rel
                dst = _safe_path(arch, rel)
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                raw = src.read_bytes()
                if dst.read_bytes() != raw:
                    raise RuntimeError(f"归档复制校验失败（字节不一致）: {rel}")
                sha256 = _sha256_bytes(raw)
                title = (
                    parse_doc_metadata(raw.decode("utf-8", errors="ignore"))["title"]
                    or Path(rel).name
                )
                batch_bytes += len(raw)
                batch_records.append(
                    {"path": rel, "sha256": sha256, "bytes": len(raw), "title": title}
                )

            total_count, total_bytes = _rebuild_manifest(arch, arch)
            list_path = _safe_path(arch, "ARCHIVE_LIST.json")
            meta = (
                json.loads(list_path.read_text(encoding="utf-8"))
                if list_path.is_file()
                else {"source_repo": root.name, "batches": [], "archived_paths": []}
            )
            batches = list(meta.get("batches", []))
            batches.append(
                {
                    "label": label,
                    "date": today.isoformat(),
                    "source_commit": source_sha,
                    "reason": reason,
                    "count": len(batch_records),
                    "bytes": batch_bytes,
                    "records": batch_records,
                }
            )
            meta["source_commit"] = source_sha
            meta["archived_count"] = total_count
            meta["archived_bytes"] = total_bytes
            meta["batches"] = batches
            meta["archived_paths"] = sorted(set(meta.get("archived_paths", [])) | candidate_set)
            list_path.write_text(
                json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )

            readme_path = _safe_path(arch, "README.md")
            existing_readme = (
                readme_path.read_text(encoding="utf-8") if readme_path.is_file() else "# Archive\n"
            )
            addition = (
                f"\n### 归档批次 `{label}`（{today.isoformat()}）\n"
                f"- **源修订**：`{root.name}@{source_sha}`\n"
                f"- **原因**：{reason}\n"
                f"- **数量与体积**：{len(batch_records)} 个文件（{batch_bytes / 1024:.1f} KB）\n"
            )
            readme_path.write_text(existing_readme.rstrip() + "\n" + addition, encoding="utf-8")

            subprocess.run(["git", "-C", str(arch), "add", "-A"], check=True)
            commit_cmd = ["git", "-C", str(arch)]
            has_name = subprocess.run(
                ["git", "-C", str(arch), "config", "user.name"], capture_output=True, text=True
            ).stdout.strip()
            has_email = subprocess.run(
                ["git", "-C", str(arch), "config", "user.email"], capture_output=True, text=True
            ).stdout.strip()
            if not has_name:
                commit_cmd.extend(["-c", "user.name=fleet-doc-gc"])
            if not has_email:
                commit_cmd.extend(["-c", "user.email=doc-gc@fleet-kit.local"])
            commit_cmd.extend(
                [
                    "commit",
                    "-m",
                    f"chore(archive): {label} — {len(batch_records)}"
                    f" files from {root.name}@{source_sha[:8]}",
                ]
            )
            subprocess.run(
                commit_cmd,
                check=True,
                capture_output=True,
                text=True,
            )
            branch = git(arch, "rev-parse", "--abbrev-ref", "HEAD").strip()
            subprocess.run(
                ["git", "-C", str(arch), "push", "origin", branch],
                check=True,
                capture_output=True,
                text=True,
            )
            archive_sha = git(arch, "rev-parse", "HEAD").strip()

        permalink_prefix = _permalink_prefix(remote_url, archive_sha)
        candidate_to_dest = {rel: f"{permalink_prefix}/{quote(rel)}" for rel in candidates}
        is_external = True
        archive_target = f"{archive_repo}@{archive_sha[:8]}"
    else:
        in_repo_root = _safe_path(root, arch_cfg["in_repo_dir"])
        batch_dir = _safe_path(in_repo_root, label)
        batch_dir.mkdir(parents=True, exist_ok=True)
        candidate_to_dest = {}

        for rel in candidates:
            src = root / rel
            dst = _safe_path(batch_dir, rel)
            if dst.exists():
                raise ValueError(f"archive candidate already exists in batch: {rel}")
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            raw = src.read_bytes()
            if dst.read_bytes() != raw:
                raise RuntimeError(f"本仓归档复制校验失败（字节不一致）: {rel}")
            sha256 = _sha256_bytes(raw)
            title = (
                parse_doc_metadata(raw.decode("utf-8", errors="ignore"))["title"] or Path(rel).name
            )
            batch_bytes += len(raw)
            dest_rel = dst.relative_to(root).as_posix()
            candidate_to_dest[rel] = dest_rel
            batch_records.append(
                {
                    "path": rel,
                    "archived_to": dest_rel,
                    "sha256": sha256,
                    "bytes": len(raw),
                    "title": title,
                }
            )

        total_count, total_bytes = _rebuild_manifest(in_repo_root, in_repo_root)
        list_path = _safe_path(in_repo_root, "ARCHIVE_LIST.json")
        meta = (
            json.loads(list_path.read_text(encoding="utf-8"))
            if list_path.is_file()
            else {"source_repo": root.name, "mode": "in-repo", "batches": [], "archived_paths": []}
        )
        batches = list(meta.get("batches", []))
        batches.append(
            {
                "label": label,
                "date": today.isoformat(),
                "source_commit": source_sha,
                "reason": reason,
                "count": len(batch_records),
                "bytes": batch_bytes,
                "records": batch_records,
            }
        )
        meta["source_commit"] = source_sha
        meta["archived_count"] = total_count
        meta["archived_bytes"] = total_bytes
        meta["batches"] = batches
        meta["archived_paths"] = sorted(set(meta.get("archived_paths", [])) | candidate_set)
        list_path.write_text(
            json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

        is_external = False
        archive_target = batch_dir.relative_to(root).as_posix()

    # Copy & SHA-256 verified; delete originals and rewrite links
    for rel in candidates:
        (root / rel).unlink()

    relinked_files = _rewrite_links(root, candidate_to_dest, policy, is_external_url=is_external)

    adr_re = _adr_path_regex(policy)
    archived_adr_names = {Path(rel).name for rel in candidates if adr_re.match(rel)}
    archived_adr_nums = sorted(
        m.group(1) for rel in candidates if (m := adr_re.match(rel)) is not None
    )
    index_updated = _sync_adr_index(root, archived_adr_names, policy)

    merged_nums: list[str] | None = None
    max_num: int | None = None
    if archived_adr_nums:
        merged_nums = sorted(set(policy.get("archived_adr_numbers", [])) | set(archived_adr_nums))
        max_num = max(
            int(policy["modules"]["adr"]["high_water_mark"]), max(int(n) for n in merged_nums)
        )
    if archive_sha is not None or archived_adr_nums:
        save_policy_updates(
            policy,
            external_ref=archive_sha,
            archived_adr_numbers=merged_nums,
            adr_high_water_mark=max_num,
        )

    visible = [
        p
        for p in git(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z").split(
            "\0"
        )
        if p and (root / p).is_file()
    ]
    broken = find_broken_adr_links(root, visible, policy)
    if broken:
        raise RuntimeError(f"归档后主仓仍存在 ADR 断链: {broken}")

    return {
        "mode": "apply",
        "archive_mode": arch_cfg["mode"],
        "archive_target": archive_target,
        "archive_sha": archive_sha,
        "batch_label": label,
        "archived_count": len(candidates),
        "archived_bytes": batch_bytes,
        "archived_paths": candidates,
        "relinked_files": relinked_files,
        "adr_index_updated": index_updated,
        "frozen_adr_numbers": archived_adr_nums,
    }
