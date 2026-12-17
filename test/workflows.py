#!/usr/bin/env python3
"""Validate the supported workflow blocks and security invariants."""

import re
import runpy
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = sorted((ROOT / ".github/workflows").glob("*.yml"))


read_blocks = runpy.run_path(str(ROOT / "packages/doc-gc/src/fleet_doc_gc/config.py"))[
    "read_blocks"
]

errors = []
for path in WORKFLOWS:
    relative = path.relative_to(ROOT)
    source = path.read_text(encoding="utf-8")
    try:
        workflow = read_blocks(source)
    except Exception as error:
        errors.append(f"{relative}: {error}")
        continue

    if "permissions" in workflow and not workflow["permissions"]:
        errors.append(f"{relative}: empty workflow permissions")

    for job_name, job in workflow.get("jobs", {}).items():
        if "permissions" in job and not job["permissions"]:
            errors.append(f"{relative}: empty permissions on {job_name}")
        for index, step in enumerate(job.get("steps", []), 1):
            actions = [key for key in ("run", "uses") if key in step]
            if len(actions) != 1:
                errors.append(
                    f"{relative}: job {job_name} step {index} must have exactly one run/uses action"
                )
            run = step.get("run", "")
            if re.search(r"git\s+push[^\n]*(?:--force(?:-with-lease)?|-f)\b", run):
                errors.append(f"{relative}: job {job_name} step {index} force-pushes")

if errors:
    print("\n".join(errors), file=sys.stderr)
    raise SystemExit(1)

print(f"workflow structure passed ({len(WORKFLOWS)} files)")
