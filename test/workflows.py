#!/usr/bin/env python3
"""Validate YAML syntax and security invariants across fleet-kit workflows."""

import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = sorted((ROOT / ".github/workflows").glob("*.yml"))


class UniqueKeyLoader(yaml.BaseLoader):
    pass


def construct_mapping(loader: UniqueKeyLoader, node: yaml.MappingNode, deep: bool = False):
    mapping = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise ValueError(f"duplicate key {key!r} at line {key_node.start_mark.line + 1}")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, construct_mapping)

errors = []
for path in WORKFLOWS:
    relative = path.relative_to(ROOT)
    source = path.read_text(encoding="utf-8")
    try:
        workflow = yaml.load(source, Loader=UniqueKeyLoader)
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
