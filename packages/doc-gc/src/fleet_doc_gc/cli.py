"""doc-gc 统一命令行入口：check-pr / audit / impact / archive。"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "fleet_doc_gc"


import argparse
import json
import subprocess
import sys
from pathlib import Path

from .archive import apply_archive, plan_archive
from .lifecycle import (
    audit_repo,
    check_pr,
    compute_impact,
    git,
    parse_iso_date,
    render_audit_markdown,
    render_impact_markdown,
    render_pr_markdown,
)


def _read_paths_args(paths_file: str | None, extra_paths: list[str]) -> list[str]:
    collected = list(extra_paths)
    if paths_file:
        collected.extend(Path(paths_file).read_text(encoding="utf-8").splitlines())
    return collected


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="doc-gc",
        description="fleet-kit 确定性文档生命周期门禁、失鲜体检与一键冷归档工具（Doc-GC）",
    )
    parser.add_argument(
        "--config",
        default="docs/doc-lifecycle.json",
        help="策略配置文件路径（默认 docs/doc-lifecycle.json）",
    )
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    sub = parser.add_subparsers(dest="command", required=True)

    p_pr = sub.add_parser("check-pr", help="PR 级写入门禁与失鲜提醒")
    p_pr.add_argument("--base", required=True, help="基线提交或引用，例如 origin/main")
    p_pr.add_argument("--today", help="覆盖当前日期 YYYY-MM-DD（仅用于确定性复测）")
    p_pr.add_argument("--format", choices=("json", "markdown"), default="markdown")
    p_pr.add_argument("--fail-on-error", action="store_true", help="存在阻断错误时返回退出码 1")

    p_audit = sub.add_parser("audit", help="全仓 Autovacuum 体检")
    p_audit.add_argument("--today", help="覆盖当前日期 YYYY-MM-DD（仅用于确定性复测）")
    p_audit.add_argument("--format", choices=("json", "markdown"), default="markdown")

    p_impact = sub.add_parser("impact", help="计算代码变更对 llmdoc 与 .spec 的文档影响面")
    p_impact.add_argument("--base", required=True, help="基线提交或引用，例如 origin/main")
    p_impact.add_argument("--format", choices=("json", "markdown"), default="json")

    p_arch = sub.add_parser("archive", help="一键文档冷归档（默认只读 --dry-run）")
    p_arch.add_argument("--paths-file", help="每行一个相对路径的候选归档清单文件")
    p_arch.add_argument(
        "--path", action="append", default=[], help="单个候选相对路径（可重复传入）"
    )
    p_arch.add_argument("--reason", required=True, help="本次归档原因（写入批次元数据）")
    p_arch.add_argument("--archive-repo-url", help="覆盖外置归档仓 Git URL 或本地 bare 仓路径")
    p_arch.add_argument("--batch-label", help="覆盖归档批次标识（默认 doc-gc-YYYY-MM-DD）")
    mode = p_arch.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="只读预览影响面（默认）")
    mode.add_argument("--apply", action="store_true", help="真实写入归档目标并更新当前主仓工作树")
    p_arch.add_argument("--format", choices=("json", "text"), default="text")

    for command in (p_pr, p_audit, p_impact, p_arch):
        command.add_argument("--repo", type=Path, default=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        root = Path(git(args.repo, "rev-parse", "--show-toplevel").strip())

        if args.command == "check-pr":
            today_val = parse_iso_date(args.today) if args.today else None
            if args.today and today_val is None:
                raise ValueError(f"无效日期格式: {args.today}")
            result = check_pr(root, args.base, config_path=args.config, today=today_val)
            output = (
                json.dumps(result, ensure_ascii=False, indent=2)
                if args.format == "json"
                else render_pr_markdown(result)
            )
            print(output, end="" if output.endswith("\n") else "\n")
            if args.fail_on_error and not result["passed"]:
                return 1
            return 0

        if args.command == "audit":
            today_val = parse_iso_date(args.today) if args.today else None
            if args.today and today_val is None:
                raise ValueError(f"无效日期格式: {args.today}")
            result = audit_repo(root, config_path=args.config, today=today_val)
            output = (
                json.dumps(result, ensure_ascii=False, indent=2)
                if args.format == "json"
                else render_audit_markdown(result)
            )
            print(output, end="" if output.endswith("\n") else "\n")
            return 0

        if args.command == "impact":
            result = compute_impact(root, args.base, config_path=args.config)
            output = (
                json.dumps(result, ensure_ascii=False, indent=2)
                if args.format == "json"
                else render_impact_markdown(result)
            )
            print(output, end="" if output.endswith("\n") else "\n")
            return 0

        raw_paths = _read_paths_args(args.paths_file, args.path)
        if args.apply:
            result = apply_archive(
                root,
                raw_paths,
                reason=args.reason,
                config_path=args.config,
                archive_repo_url=args.archive_repo_url,
                batch_label=args.batch_label,
            )
        else:
            result = plan_archive(root, raw_paths, config_path=args.config)

        if args.format == "json":
            print(json.dumps(result, ensure_ascii=False, indent=2))
        elif result["mode"] == "dry-run":
            print(
                f"[DRY-RUN] 候选 {result['candidate_count']}"
                f" 份（{result['total_bytes'] / 1024:.1f} KB）"
            )
            print(f"  归档模式: {result['archive_mode']} → {result['archive_target']}")
            print(f"  待冻结 ADR 编号: {result['adr_numbers_to_freeze']}")
            print(
                f"  需自动改链文件 ({len(result['files_to_relink'])}): {result['files_to_relink']}"
            )
        else:
            print(
                f"[APPLIED] 已归档 {result['archived_count']} 份至 "
                f"{result['archive_mode']}:{result['archive_target']}"
            )
            print(
                f"  改链文件: {len(result['relinked_files'])}"
                f"，索引已更新: {result['adr_index_updated']}"
            )
        return 0
    except (
        subprocess.CalledProcessError,
        OSError,
        ValueError,
        RuntimeError,
        KeyError,
        TypeError,
    ) as exc:
        print(f"doc-gc 执行失败: {exc}", file=sys.stderr)
        return 2 if args.command in {"check-pr", "audit", "impact"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
