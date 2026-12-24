"""Read-only decisions for branch cleanup and pull request synchronization."""

if __name__ == "__main__" and not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "fleet_core"


import argparse
import json
import sys
from pathlib import Path


def evaluate_closed_branch(
    *,
    branch: str,
    expected_sha: str,
    current_sha: str | None,
    default_branch: str = "main",
    open_count: int | None = None,
) -> dict:
    if not branch.strip() or branch != branch.strip():
        reason = "invalid branch"
    elif branch in (default_branch, "main", "master", "dev", "uat", "release") or branch.startswith(
        ("release/", "standby/")
    ):
        reason = "protected branch"
    elif type(open_count) is not int or open_count != 0:
        reason = "branch has open pull requests or unknown count"
    elif not current_sha or not current_sha.strip():
        reason = "branch tip unavailable"
    elif current_sha != expected_sha:
        reason = "branch tip changed"
    else:
        return {"delete": True, "branch": branch, "reason": "closed branch at expected tip"}
    return {"delete": False, "branch": branch, "reason": reason}


def _normalize(pr):
    if not isinstance(pr, dict) or "iid" not in pr:
        return pr
    author = pr.get("author")
    labels = pr.get("labels")
    source, target = pr.get("source_project_id"), pr.get("target_project_id")
    state = pr.get("detailed_merge_status")
    draft = pr.get("draft", pr.get("work_in_progress"))
    return dict(
        number=pr["iid"],
        isDraft=True if pr.get("work_in_progress") is True else draft,
        state="OPEN" if pr.get("state") == "opened" else None,
        baseRefName=pr.get("target_branch"),
        headRefOid=pr.get("sha"),
        mergeStateStatus="BEHIND" if state == "need_rebase" else state,
        isCrossRepository=not (
            type(source) is int and type(target) is int and source == target > 0
        ),
        author={"login": author.get("username")} if isinstance(author, dict) else None,
        labels=(
            [
                {"name": item["name"]}
                if isinstance(item, dict) and isinstance(item.get("name"), str)
                else ({"name": item} if isinstance(item, str) else item)
                for item in labels
            ]
            if isinstance(labels, list)
            else None
        ),
        assignees=pr.get("assignees"),
    )


def evaluate_sync_candidate(pr: dict, *, owner: str, base_branch: str = "main") -> dict:
    pr = _normalize(pr)
    if not isinstance(pr, dict):
        reason = "expected a pull request object"
    elif (
        pr.get("state") != "OPEN" or not base_branch.strip() or pr.get("baseRefName") != base_branch
    ):
        reason = "not open against target branch"
    elif pr.get("isDraft") is not False or pr.get("isCrossRepository") is not False:
        reason = "requires a same-repository non-draft pull request"
    elif (
        not owner.strip()
        or not isinstance(pr.get("author"), dict)
        or pr["author"].get("login") != owner
    ):
        reason = "owner mismatch"
    elif pr.get("assignees") != []:
        reason = "requires an empty assignee list"
    elif not isinstance(pr.get("labels"), list) or any(
        not isinstance(label, dict)
        or not isinstance(label.get("name"), str)
        or not label["name"].strip()
        or label["name"] in {"agent:in-progress", "agent:update-branch", "agent:blocked"}
        for label in pr["labels"]
    ):
        reason = "blocked or invalid labels"
    elif pr.get("mergeStateStatus") != "BEHIND":
        reason = "branch is not behind"
    elif not isinstance(pr.get("headRefOid"), str) or not pr["headRefOid"].strip():
        reason = "missing head SHA"
    else:
        return {"eligible": True, "head_sha": pr["headRefOid"], "reason": "ready to sync"}
    return {"eligible": False, "head_sha": "", "reason": reason}


def summarize_open_prs(prs: list[dict]) -> list[str]:
    if not isinstance(prs, list):
        raise ValueError("expected a list of pull requests")
    lines = []
    for pr in prs:
        pr = _normalize(pr)
        if not isinstance(pr, dict) or not isinstance(pr.get("isDraft"), bool):
            raise ValueError("invalid pull request")
        if pr["isDraft"]:
            continue
        if (
            type(pr.get("number")) is not int
            or pr["number"] <= 0
            or not isinstance(pr.get("mergeStateStatus"), str)
            or not pr["mergeStateStatus"].strip()
        ):
            raise ValueError("invalid pull request summary")
        lines.append(f"#{pr['number']}: {pr['mergeStateStatus']}")
    return lines


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    closed = commands.add_parser("check-closed-branch")
    closed.add_argument("--branch", required=True)
    closed.add_argument("--expected-sha", required=True)
    closed.add_argument("--current-sha")
    closed.add_argument("--default-branch", default="main")
    closed.add_argument(
        "--open-count", type=int, help="observed open PR count (required for deletion)"
    )
    closed.add_argument("--require-deletable", action="store_true")
    sync = commands.add_parser("check-sync-candidate")
    sync.add_argument("--owner", required=True)
    sync.add_argument("--base-branch", default="main")
    summary = commands.add_parser("summarize-open-prs")
    for command in (sync, summary):
        command.add_argument("--input", default="-", help="JSON file or - for stdin")
    for command in (closed, sync):
        command.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "check-closed-branch":
        result = evaluate_closed_branch(
            branch=args.branch,
            expected_sha=args.expected_sha,
            current_sha=args.current_sha,
            default_branch=args.default_branch,
            open_count=args.open_count,
        )
        failed = args.require_deletable and not result["delete"]
    else:
        try:
            data = (
                json.load(sys.stdin)
                if args.input == "-"
                else json.loads(Path(args.input).read_text(encoding="utf-8"))
            )
            if args.command == "summarize-open-prs":
                for line in summarize_open_prs(data):
                    print(line)
                return 0
            result = evaluate_sync_candidate(data, owner=args.owner, base_branch=args.base_branch)
        except (OSError, ValueError) as exc:
            print(f"invalid input: {exc}", file=sys.stderr)
            return 1
        failed = not result["eligible"]
    print(json.dumps(result) if args.json else result["reason"])
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
