"""fleet-doc-gc 全模式确定性单测：写入门禁、降级扫描、本仓/外仓归档与 CLI 契约。"""

from __future__ import annotations

import json
import subprocess
from datetime import date
from pathlib import Path

import pytest

from fleet_doc_gc.archive import apply_archive, plan_archive
from fleet_doc_gc.cli import main as cli_main
from fleet_doc_gc.lifecycle import audit_repo, check_pr, render_audit_markdown, render_pr_markdown


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True)


def _init_repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test Bot")
    _git(repo, "config", "user.email", "test@example.com")
    return repo


def _commit(repo: Path, msg: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", msg)
    return _git(repo, "rev-parse", "HEAD").strip()


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_full_adr_and_sunset_gates_with_legacy_schema_compat(tmp_path: Path):
    repo = _init_repo(tmp_path)
    _write(
        repo / "docs/doc-lifecycle.json",
        json.dumps(
            {
                "schema": "aiops.doc_lifecycle/v1",
                "archive_repo": "owner/archive",
                "archive_ref": "abc123",
                "adr_high_water_mark": 10,
                "archived_adr_numbers": ["0003"],
                "protected_paths": ["docs/README.md", "docs/doc-lifecycle.json"],
            }
        ),
    )
    _write(repo / "docs/adr-index.md", "# ADR Index\n- [0001](adr/0001-base.md)\n")
    _write(repo / "docs/adr/0001-base.md", "---\nstatus: accepted\n---\n# Base\n")
    _write(repo / "src/app.py", "print('hi')\n")
    _write(repo / "README.md", "Uses src/app.py\n")
    base = _commit(repo, "init")

    # Add bad ADR reusing archived number 0003, missing repeal on 0001, temporary without expires_after, delete src/app.py
    _write(
        repo / "docs/adr/0003-reused.md",
        "---\nstatus: accepted\nsupersedes: ['0001']\n---\n# Reused\n",
    )
    _write(repo / "docs/temp.md", "---\nstatus: temporary\n---\n# Temp\n")
    (repo / "src/app.py").unlink()
    _commit(repo, "bad pr")

    res = check_pr(repo, base, today=date(2026, 11, 28))
    assert not res["passed"]
    codes = {e["code"] for e in res["errors"]}
    assert "reused_archived_adr_number" in codes
    assert "unindexed_active_adr" in codes
    assert "missing_explicit_repeal" in codes
    assert "missing_sunset_date" in codes
    adv_codes = {a["code"] for a in res["advisories"]}
    assert "ghost_path_reference" in adv_codes
    assert "存在阻断错误" in render_pr_markdown(res)


def test_zero_llmdoc_zero_adr_dated_docs_degradation_and_in_repo_archive(tmp_path: Path):
    """模拟 ranlei-blog：无 llmdoc、无 docs/adr，仅扫描带日期超期文档并执行本仓冷归档。"""
    repo = _init_repo(tmp_path, "blog")
    _write(
        repo / "docs/doc-lifecycle.json",
        json.dumps(
            {
                "schema": "fleet.doc_lifecycle/v1",
                "modules": {
                    "adr": {"enabled": False},
                    "llmdoc": {"enabled": False},
                    "validation_receipts": {"enabled": False},
                    "dated_docs": {"enabled": True, "paths": ["docs/"], "stale_days": 90},
                },
                "archive": {"mode": "in-repo", "in_repo_dir": "docs/_archive"},
                "protected_paths": ["docs/README.md", "docs/doc-lifecycle.json"],
            }
        ),
    )
    _write(repo / "docs/README.md", "# Docs\nSee [Old Redesign](codenest-redesign-2026-07-16.md)\n")
    _write(repo / "docs/codenest-redesign-2026-07-16.md", "# CodeNest Redesign\nOld spec.\n")
    _write(
        repo / "docs/held-design-2026-06-01.md",
        "---\nhold: true\n---\n# Held Design\nMust stay.\n",
    )
    _write(repo / "docs/fresh-2026-11-20.md", "# Fresh\nNew.\n")
    _write(repo / "archetypes/default.md", '---\ntitle: "{{ replace .Name "-" " " | title }}"\n---\n')
    _commit(repo, "init blog")

    # Use future date so commit date (today) is >= 90 days old
    audit = audit_repo(repo, today=date(2027, 4, 1))
    assert audit["modules"] == {
        "adr": False,
        "llmdoc": False,
        "validation_receipts": False,
        "dated_docs": True,
    }
    assert audit["archive_mode"] == "in-repo"
    stale_paths = [item["path"] for item in audit["stale_dated_docs"]]
    assert "docs/codenest-redesign-2026-07-16.md" in stale_paths
    assert "docs/held-design-2026-06-01.md" not in stale_paths
    md = render_audit_markdown(audit)
    assert "<!-- fleet-doc-lifecycle-ledger -->" in md
    assert "超期带日期文档候选" in md

    # Reject hold: true
    with pytest.raises(ValueError, match="Legal Hold"):
        plan_archive(repo, ["docs/held-design-2026-06-01.md"])

    # Dry-run & apply in-repo archive
    plan = plan_archive(repo, ["docs/codenest-redesign-2026-07-16.md"])
    assert plan["archive_mode"] == "in-repo"
    assert plan["files_to_relink"] == ["docs/README.md"]

    applied = apply_archive(
        repo,
        ["docs/codenest-redesign-2026-07-16.md"],
        reason="归档过时设计稿",
        batch_label="batch-2027-04",
        today=date(2027, 4, 1),
    )
    assert applied["archived_count"] == 1
    assert not (repo / "docs/codenest-redesign-2026-07-16.md").exists()
    archived_copy = repo / "docs/_archive/batch-2027-04/docs/codenest-redesign-2026-07-16.md"
    assert archived_copy.is_file()
    assert (repo / "docs/_archive/MANIFEST.sha256").is_file()
    assert (repo / "docs/_archive/ARCHIVE_LIST.json").is_file()
    assert "_archive/batch-2027-04/docs/codenest-redesign-2026-07-16.md" in (repo / "docs/README.md").read_text()

    # Re-audit after in-repo archive should ignore docs/_archive/
    _commit(repo, "archived")
    audit_after = audit_repo(repo, today=date(2027, 4, 1))
    assert "docs/_archive/batch-2027-04/docs/codenest-redesign-2026-07-16.md" not in [
        i["path"] for i in audit_after["stale_dated_docs"]
    ]


def test_external_repo_archive_and_cli_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    bare = tmp_path / "archive.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
    seed = _init_repo(tmp_path, "seed")
    _write(seed / "README.md", "# History Archive\n")
    _commit(seed, "init archive")
    _git(seed, "remote", "add", "origin", str(bare))
    _git(seed, "push", "-u", "origin", "main")

    repo = _init_repo(tmp_path, "main-repo")
    _write(
        repo / "docs/doc-lifecycle.json",
        json.dumps(
            {
                "schema": "fleet.doc_lifecycle/v1",
                "modules": {
                    "adr": {"enabled": True, "dir": "docs/adr", "index": "docs/adr-index.md", "high_water_mark": 2},
                    "llmdoc": {"enabled": False},
                    "validation_receipts": {"enabled": False},
                },
                "archive": {"mode": "external-repo", "external_repo": "owner/history-archive", "external_ref": None},
                "protected_paths": ["docs/README.md", "docs/adr-index.md", "docs/doc-lifecycle.json"],
            }
        ),
    )
    _write(
        repo / "docs/adr-index.md",
        "# Index\n当前生效的 2 份核心架构决策\n- [0001](adr/0001-old.md)\n- [0002](adr/0002-new.md)\n",
    )
    _write(repo / "docs/adr/0001-old.md", "---\nstatus: superseded\nsuperseded_by: '0002'\n---\n# Old\n")
    _write(repo / "docs/adr/0002-new.md", "---\nstatus: accepted\n---\n# New\nSee [Old](0001-old.md).\n")
    _commit(repo, "init main")

    monkeypatch.chdir(repo)
    assert cli_main(["audit", "--format", "json"]) == 0
    assert (
        cli_main(
            [
                "archive",
                "--path",
                "docs/adr/0001-old.md",
                "--reason",
                "归档历史 ADR",
                "--archive-repo-url",
                str(bare),
                "--apply",
                "--format",
                "json",
            ]
        )
        == 0
    )

    assert not (repo / "docs/adr/0001-old.md").exists()
    new_text = (repo / "docs/adr/0002-new.md").read_text()
    assert "https://github.com/owner/history-archive/blob/" in new_text
    assert "当前生效的 1 份核心架构决策" in (repo / "docs/adr-index.md").read_text()
    updated_cfg = json.loads((repo / "docs/doc-lifecycle.json").read_text())
    assert "0001" in updated_cfg["archived_adr_numbers"]
    assert updated_cfg["archive"]["external_ref"] is not None
