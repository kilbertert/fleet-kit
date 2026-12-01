"""Load current and legacy document lifecycle policies."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from typing import Any

SUPPORTED_SCHEMAS = frozenset({"fleet.doc_lifecycle/v1", "aiops.doc_lifecycle/v1"})

DEFAULT_THRESHOLDS: dict[str, int] = {
    "tombstone_cooldown_days": 30,
    "unreachable_receipt_cooldown_days": 60,
    "llmdoc_drift_commits": 20,
    "bloat_tombstone_adrs": 12,
    "bloat_active_adrs": 160,
    "bloat_unreachable_receipts": 30,
    "bloat_stale_dated_docs": 5,
}

DEFAULT_CODE_PREFIXES = [
    "src/",
    "services/",
    "app/",
    "deploy/",
    "ops/",
    "tools/",
    "scripts/",
    "tests/",
]
DEFAULT_DOC_SCAN_PREFIXES = ["docs/", "deploy/", "ops/", "llmdoc/"]
DEFAULT_DOC_ROOT_FILES = ["README.md", "AGENTS.md", "CLAUDE.md", "GLOSSARY.md"]


def _normalize_prefix(prefix: str) -> str:
    clean = prefix.strip().lstrip("./")
    if clean and not clean.endswith("/"):
        return clean + "/"
    return clean


def load_policy(root: Path, config_path: str | Path = "docs/doc-lifecycle.json") -> dict[str, Any]:
    """加载并标准化策略配置，自动补全可选模块默认值并兼容旧版 aiops.doc_lifecycle/v1。"""
    resolved = Path(config_path)
    if not resolved.is_absolute():
        resolved = root / resolved
    if not resolved.is_file():
        raise ValueError(f"缺少文档生命周期策略配置: {resolved}")

    raw = json.loads(resolved.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or raw.get("schema") not in SUPPORTED_SCHEMAS:
        raise ValueError(
            f"无效的文档生命周期策略 schema: {resolved} "
            f"(got {raw.get('schema') if isinstance(raw, dict) else type(raw).__name__})"
        )

    policy = deepcopy(raw)
    is_legacy = raw.get("schema") == "aiops.doc_lifecycle/v1"

    # Thresholds
    thresholds = dict(DEFAULT_THRESHOLDS)
    if isinstance(raw.get("thresholds"), dict):
        for k, v in raw["thresholds"].items():
            if isinstance(v, int):
                thresholds[k] = v
    policy["thresholds"] = thresholds

    # Modules
    raw_modules = raw.get("modules") if isinstance(raw.get("modules"), dict) else {}

    raw_adr = raw_modules.get("adr") if isinstance(raw_modules.get("adr"), dict) else {}
    adr_dir = str(raw_adr.get("dir", "docs/adr")).strip().rstrip("/")
    adr_index = raw_adr.get("index", "docs/adr-index.md")
    adr_enabled = bool(raw_adr.get("enabled", True if is_legacy else (root / adr_dir).is_dir()))
    adr_hwm = int(raw_adr.get("high_water_mark", raw.get("adr_high_water_mark", 0)))

    raw_llmdoc = raw_modules.get("llmdoc") if isinstance(raw_modules.get("llmdoc"), dict) else {}
    llmdoc_dir = str(raw_llmdoc.get("dir", "llmdoc")).strip().rstrip("/")
    llmdoc_enabled = bool(raw_llmdoc.get("enabled", (root / llmdoc_dir).is_dir()))

    raw_val = (
        raw_modules.get("validation_receipts")
        if isinstance(raw_modules.get("validation_receipts"), dict)
        else {}
    )
    val_dir = str(raw_val.get("dir", "docs/validation")).strip().rstrip("/")
    val_enabled = bool(raw_val.get("enabled", (root / val_dir).is_dir()))

    raw_dated = (
        raw_modules.get("dated_docs") if isinstance(raw_modules.get("dated_docs"), dict) else {}
    )
    dated_paths = [
        _normalize_prefix(p)
        for p in raw_dated.get("paths", ["docs/"])
        if isinstance(p, str) and p.strip()
    ]
    dated_enabled = bool(raw_dated.get("enabled", False))
    dated_stale_days = int(raw_dated.get("stale_days", 90))

    policy["modules"] = {
        "adr": {
            "enabled": adr_enabled,
            "dir": adr_dir,
            "index": str(adr_index).strip() if adr_index else None,
            "high_water_mark": adr_hwm,
        },
        "llmdoc": {
            "enabled": llmdoc_enabled,
            "dir": llmdoc_dir,
        },
        "validation_receipts": {
            "enabled": val_enabled,
            "dir": val_dir,
        },
        "dated_docs": {
            "enabled": dated_enabled,
            "paths": dated_paths,
            "stale_days": dated_stale_days,
        },
    }

    # Archive backend
    raw_archive = raw.get("archive") if isinstance(raw.get("archive"), dict) else {}
    if raw_archive:
        archive_mode = str(raw_archive.get("mode", "in-repo")).strip()
        in_repo_dir = str(raw_archive.get("in_repo_dir", "docs/_archive")).strip().rstrip("/")
        external_repo = raw_archive.get("external_repo") or raw.get("archive_repo")
        external_ref = raw_archive.get("external_ref") or raw.get("archive_ref")
    elif raw.get("archive_repo"):
        archive_mode = "external-repo"
        in_repo_dir = "docs/_archive"
        external_repo = raw.get("archive_repo")
        external_ref = raw.get("archive_ref")
    else:
        archive_mode = "in-repo"
        in_repo_dir = "docs/_archive"
        external_repo = None
        external_ref = None

    if archive_mode not in {"external-repo", "in-repo"}:
        raise ValueError(f"不支持的 archive.mode: {archive_mode}")
    if archive_mode == "external-repo" and not external_repo:
        raise ValueError("archive.mode 为 external-repo 时必须配置 external_repo")

    policy["archive"] = {
        "mode": archive_mode,
        "in_repo_dir": in_repo_dir,
        "external_repo": external_repo,
        "external_ref": external_ref,
    }

    # Keep top-level mirrors for backward compatibility
    policy["adr_high_water_mark"] = adr_hwm
    policy["archived_adr_numbers"] = list(raw.get("archived_adr_numbers", []))
    policy["gc_roots"] = list(
        raw.get("gc_roots", ["README.md", "AGENTS.md", "CLAUDE.md", "docs/README.md"])
    )
    policy["protected_paths"] = list(
        raw.get("protected_paths", ["docs/README.md", "docs/doc-lifecycle.json"])
    )
    policy["code_prefixes"] = [
        _normalize_prefix(p)
        for p in raw.get("code_prefixes", DEFAULT_CODE_PREFIXES)
        if isinstance(p, str)
    ]
    policy["doc_scan_prefixes"] = [
        _normalize_prefix(p)
        for p in raw.get("doc_scan_prefixes", DEFAULT_DOC_SCAN_PREFIXES)
        if isinstance(p, str)
    ]
    policy["doc_root_files"] = list(raw.get("doc_root_files", DEFAULT_DOC_ROOT_FILES))
    policy["_config_path"] = str(resolved)
    policy["_raw"] = raw
    return policy


def save_policy_updates(
    policy: dict[str, Any],
    *,
    external_ref: str | None = None,
    archived_adr_numbers: list[str] | None = None,
    adr_high_water_mark: int | None = None,
) -> None:
    """按原始 schema 形态写回更新后的策略文件，避免无谓格式漂移。"""
    config_path = Path(policy["_config_path"])
    raw = deepcopy(policy["_raw"])
    is_legacy = raw.get("schema") == "aiops.doc_lifecycle/v1"

    if external_ref is not None:
        if is_legacy or "archive_ref" in raw:
            raw["archive_ref"] = external_ref
        if isinstance(raw.get("archive"), dict):
            raw["archive"]["external_ref"] = external_ref

    if archived_adr_numbers is not None:
        raw["archived_adr_numbers"] = archived_adr_numbers

    if adr_high_water_mark is not None:
        if is_legacy or "adr_high_water_mark" in raw:
            raw["adr_high_water_mark"] = adr_high_water_mark
        if isinstance(raw.get("modules"), dict) and isinstance(raw["modules"].get("adr"), dict):
            raw["modules"]["adr"]["high_water_mark"] = adr_high_water_mark

    config_path.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
