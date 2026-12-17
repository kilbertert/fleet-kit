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
            (root / "VERSION").write_text("1.0.0\n")
            config.update(conflict_surface={}, architecture={"version_sync": {}})
            (root / ".fleet-kit.json").write_text(json.dumps(config))
            self.assertEqual(run("prepare_release", "--check").strip(), "1.0.0")
            for command in (
                ("conflict_surface", "--check"),
                ("workspace_hygiene", "--all"),
                ("arch_fitness", "--check", "all"),
            ):
                self.assertTrue(json.loads(run(*command, "--json"))["ok"])
            self.assertIn("projects", json.loads(run("onboard", "detect", "--json")))
            subprocess.run(
                [
                    "git",
                    "-c",
                    "user.email=test@example.org",
                    "-c",
                    "user.name=Test",
                    "commit",
                    "-qm",
                    "baseline",
                ],
                cwd=root,
                check=True,
            )
            self.assertTrue(json.loads(run("gate_integrity", "--base", "HEAD", "--json"))["ok"])
            config["schema"] = "unknown"
            (root / ".fleet-kit.json").write_text(json.dumps(config))
            with self.assertRaises(subprocess.CalledProcessError):
                run("ci_gate", "--self-check")


if __name__ == "__main__":
    unittest.main()
