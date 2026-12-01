"""Exercise the public CLIs by file path with no installed Python packages."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CORE = Path(__file__).resolve().parents[1] / "packages/fleet_core"


class KernelTest(unittest.TestCase):
    def test_consumer(self):
        with tempfile.TemporaryDirectory(prefix="fleet+consumer") as tmp:
            root = Path(tmp)
            config = {
                "schema": "fleet.config/v1",
                "fleet_kit_ref": "v1",
                "consensus_compatibility": "1",
                "domain_topology": {
                    "domains": {"app": {"role": "stream", "summary": "App", "globs": ["**"]}}
                },
                "ci_gate": {"docs_globs": ["**/*.md"]},
            }
            (root / ".fleet-kit.json").write_text(json.dumps(config))
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            subprocess.run(["git", "add", ".fleet-kit.json"], cwd=root, check=True)

            def run(module, *args):
                return subprocess.check_output(
                    [sys.executable, "-IS", str(CORE / (module + ".py")), *args],
                    cwd=root,
                    input="{}",
                    text=True,
                )

            self.assertIn("1 tracked files", run("domain_topology", "--self-check"))
            self.assertIn("app[stream]", run("domain_hook"))
            self.assertIn("schema ok", run("ci_gate", "--self-check"))
            self.assertEqual(
                json.loads(run("ci_gate", "--plan", "--paths", "a.md"))["tier"], "docs"
            )
            self.assertIn("all checks passed", run("policy_gate", "--all"))
            self.assertIn("adr check ok", run("adr_check", "--all"))
            check = (
                "repo_hygiene",
                "check-closed-branch",
                "--expected-sha",
                "abc",
                "--current-sha",
                "abc",
                "--json",
                "--branch",
            )
            self.assertFalse(json.loads(run(*check, "topic"))["delete"])
            self.assertFalse(json.loads(run(*check, "release", "--open-count", "0"))["delete"])
            self.assertTrue(json.loads(run(*check, "topic", "--open-count", "0"))["delete"])
            config["schema"] = "unknown"
            (root / ".fleet-kit.json").write_text(json.dumps(config))
            with self.assertRaises(subprocess.CalledProcessError):
                run("ci_gate", "--self-check")
