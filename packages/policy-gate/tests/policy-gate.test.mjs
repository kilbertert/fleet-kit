import test from "node:test";
import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import { mkdtempSync, mkdirSync, writeFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = dirname(fileURLToPath(import.meta.url));
const GATE = join(__dirname, "..", "policy-gate.mjs");

function git(cwd, args) {
  return execFileSync("git", args, {
    cwd,
    encoding: "utf8",
    env: {
      ...process.env,
      GIT_AUTHOR_NAME: "Test",
      GIT_AUTHOR_EMAIL: "test@example.com",
      GIT_COMMITTER_NAME: "Test",
      GIT_COMMITTER_EMAIL: "test@example.com",
    },
  }).trim();
}

function makeRepo() {
  const dir = mkdtempSync(join(tmpdir(), "fleet-policy-gate-"));
  git(dir, ["init", "-b", "main"]);
  mkdirSync(join(dir, "docs", "adr"), { recursive: true });
  writeFileSync(
    join(dir, "docs", "adr", "0001-initial-choice.md"),
    "---\nstatus: accepted\n---\n# Initial Choice\n\n## Alternatives\n- Do nothing.\n",
  );
  writeFileSync(
    join(dir, ".fleet-kit.json"),
    JSON.stringify(
      {
        schema: "fleet.config/v1",
        fleet_kit_ref: "v1",
        consensus_compatibility: ">=1.0.0 <2.0.0",
        policy_gate: {
          adr_check: true,
          custom_checks: ["test -f docs/adr/0001-initial-choice.md"],
        },
      },
      null,
      2,
    ),
  );
  git(dir, ["add", "-A"]);
  git(dir, ["commit", "-m", "chore: init"]);
  return dir;
}

test("policy-gate passes valid config, ADR check, and custom_checks", () => {
  const dir = makeRepo();
  try {
    const base = git(dir, ["rev-parse", "HEAD"]);
    writeFileSync(join(dir, "README.md"), "# Hello\n");
    git(dir, ["add", "README.md"]);
    git(dir, ["commit", "-m", "docs: add readme"]);

    const res = spawnSync(process.execPath, [GATE, "--repo", dir, "--base", base], { encoding: "utf8" });
    assert.equal(res.status, 0, res.stderr || res.stdout);
    assert.match(res.stdout, /policy-gate: all checks passed/);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("policy-gate fails closed on invalid .fleet-kit.json schema", () => {
  const dir = makeRepo();
  try {
    writeFileSync(join(dir, ".fleet-kit.json"), JSON.stringify({ schema: "wrong/v0" }));
    const res = spawnSync(process.execPath, [GATE, "--repo", dir, "--all"], { encoding: "utf8" });
    assert.notEqual(res.status, 0);
    assert.match(res.stderr, /fleet\.config\/v1/);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("policy-gate fails closed when a custom_check fails", () => {
  const dir = makeRepo();
  try {
    writeFileSync(
      join(dir, ".fleet-kit.json"),
      JSON.stringify({
        schema: "fleet.config/v1",
        fleet_kit_ref: "v1",
        consensus_compatibility: ">=1.0.0 <2.0.0",
        policy_gate: { adr_check: false, custom_checks: ["exit 42"] },
      }),
    );
    const res = spawnSync(process.execPath, [GATE, "--repo", dir, "--all"], { encoding: "utf8" });
    assert.equal(res.status, 42);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
