import test from "node:test";
import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import { mkdtempSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import { parseJunitXml } from "../ci-gate.mjs";

const __dirname = dirname(fileURLToPath(import.meta.url));
const CI_GATE = join(__dirname, "..", "ci-gate.mjs");
const POLICY_GATE = join(__dirname, "..", "policy-gate.mjs");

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

function defaultCiGateConfig() {
  return {
    schema: "fleet.config/v1",
    fleet_kit_ref: "v1",
    consensus_compatibility: ">=1.0.0 <2.0.0",
    policy_gate: { adr_check: false, custom_checks: [] },
    ci_gate: {
      docs_globs: ["docs/**/*.md", "*.md", "llmdoc/**/*.mdx", ".spec/**"],
      docs_test_pattern: "docs/|llmdoc/|README\\.md",
      routes: {
        docker: ["deploy/dify**", "tests/dify/test_dify_docker.py", ".fleet-kit.json"],
        console: ["services/console/**", ".fleet-kit.json"],
      },
      sharding: {
        shards: 3,
        test_roots: ["tests"],
        include: "test_*.py",
        weights: {
          "tests/test_heavy_a.py": 80,
          "tests/test_heavy_b.py": 70,
          "tests/test_heavy_c.py": 65,
          "tests/test_med_d.py": 30,
        },
      },
      junit_gate: {
        full_floor: 100,
        docs_floor: 10,
        max_skipped: 2,
      },
    },
  };
}

function makeRepo(config = defaultCiGateConfig()) {
  const dir = mkdtempSync(join(tmpdir(), "fleet-ci-gate-"));
  git(dir, ["init", "-b", "main"]);
  mkdirSync(join(dir, "src"), { recursive: true });
  mkdirSync(join(dir, "docs"), { recursive: true });
  mkdirSync(join(dir, "llmdoc"), { recursive: true });
  mkdirSync(join(dir, "tests", "dify"), { recursive: true });
  writeFileSync(join(dir, ".fleet-kit.json"), JSON.stringify(config, null, 2));
  writeFileSync(join(dir, "src", "app.py"), "x = 1\n");
  writeFileSync(join(dir, "docs", "guide.md"), "# Guide\n");
  writeFileSync(join(dir, "llmdoc", "intro.mdx"), "# Intro\n");
  writeFileSync(join(dir, "tests", "test_docs_guard.py"), 'PATH = "docs/guide.md"\n');
  writeFileSync(join(dir, "tests", "test_heavy_a.py"), "def test_a(): pass\n");
  writeFileSync(join(dir, "tests", "test_heavy_b.py"), "def test_b(): pass\n");
  writeFileSync(join(dir, "tests", "test_heavy_c.py"), "def test_c(): pass\n");
  writeFileSync(join(dir, "tests", "test_med_d.py"), "def test_d(): pass\n");
  writeFileSync(join(dir, "tests", "test_small_e.py"), "def test_e(): pass\n");
  writeFileSync(join(dir, "tests", "dify", "test_dify_docker.py"), "def test_docker(): pass\n");
  git(dir, ["add", "-A"]);
  git(dir, ["commit", "-m", "chore: init"]);
  return dir;
}

test("self-check skips cleanly when ci_gate is absent and validates schema when present", () => {
  const dir = makeRepo();
  try {
    let res = spawnSync(process.execPath, [CI_GATE, "--repo", dir, "--self-check"], { encoding: "utf8" });
    assert.equal(res.status, 0, res.stderr || res.stdout);
    assert.match(res.stdout, /schema ok/);

    // Invalid shards count must fail closed through both ci-gate and policy-gate.
    const bad = defaultCiGateConfig();
    bad.ci_gate.sharding.shards = 0;
    writeFileSync(join(dir, ".fleet-kit.json"), JSON.stringify(bad, null, 2));
    res = spawnSync(process.execPath, [POLICY_GATE, "--repo", dir, "--all"], { encoding: "utf8" });
    assert.notEqual(res.status, 0);
    assert.match(res.stderr, /sharding\.shards/);

    // Absent ci_gate is opt-in and exits 0.
    const withoutCi = {
      schema: "fleet.config/v1",
      fleet_kit_ref: "v1",
      consensus_compatibility: ">=1.0.0 <2.0.0",
      policy_gate: { adr_check: false },
    };
    writeFileSync(join(dir, ".fleet-kit.json"), JSON.stringify(withoutCi, null, 2));
    res = spawnSync(process.execPath, [CI_GATE, "--repo", dir, "--self-check"], { encoding: "utf8" });
    assert.equal(res.status, 0);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("plan uses three-dot merge-base diff so unrelated main advances do not pollute docs PRs", () => {
  const dir = makeRepo();
  try {
    git(dir, ["checkout", "-b", "docs/llmdoc-only"]);
    writeFileSync(join(dir, "llmdoc", "intro.mdx"), "# Updated Intro\n");
    git(dir, ["add", "llmdoc/intro.mdx"]);
    git(dir, ["commit", "-m", "docs: update llmdoc"]);
    const prHead = git(dir, ["rev-parse", "HEAD"]);

    // Advance main with a code + docker change AFTER the docs branch forked.
    git(dir, ["checkout", "main"]);
    mkdirSync(join(dir, "deploy", "dify-36"), { recursive: true });
    writeFileSync(join(dir, "deploy", "dify-36", "patch.txt"), "changed\n");
    writeFileSync(join(dir, "src", "app.py"), "x = 2\n");
    git(dir, ["add", "-A"]);
    git(dir, ["commit", "-m", "feat: advance main"]);
    const mainTip = git(dir, ["rev-parse", "HEAD"]);

    const ghOut = join(dir, "github_output.txt");
    const res = spawnSync(
      process.execPath,
      [CI_GATE, "--repo", dir, "--plan", "--base", mainTip, "--head", prHead, "--github-output", ghOut, "--json"],
      { encoding: "utf8" },
    );
    assert.equal(res.status, 0, res.stderr || res.stdout);
    const plan = JSON.parse(res.stdout);
    assert.equal(plan.tier, "docs");
    assert.deepEqual(plan.shards, [1]);
    assert.equal(plan.floor, 10);
    assert.deepEqual(plan.routes, { docker: false, console: false });

    const outText = readFileSync(ghOut, "utf8");
    assert.match(outText, /^tier=docs$/m);
    assert.match(outText, /^shards_json=\[1\]$/m);
    assert.match(outText, /^route_docker=false$/m);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("plan catches code-to-docs renames via --no-renames and routes full tier accurately", () => {
  const dir = makeRepo();
  try {
    const base = git(dir, ["rev-parse", "HEAD"]);
    git(dir, ["checkout", "-b", "refactor/rename-to-docs"]);
    git(dir, ["mv", "src/app.py", "docs/app.md"]);
    git(dir, ["commit", "-m", "refactor: move file to docs"]);
    const head = git(dir, ["rev-parse", "HEAD"]);

    const res = spawnSync(
      process.execPath,
      [CI_GATE, "--repo", dir, "--plan", "--base", base, "--head", head, "--json"],
      { encoding: "utf8" },
    );
    assert.equal(res.status, 0, res.stderr);
    const plan = JSON.parse(res.stdout);
    assert.equal(plan.tier, "full");
    assert.deepEqual(plan.shards, [1, 2, 3]);
    assert.ok(plan.changed.includes("src/app.py"));
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("plan fails closed on missing refs, empty diff, or zero docs test matches", () => {
  const dir = makeRepo();
  try {
    // Missing refs -> full + all routes true.
    let res = spawnSync(process.execPath, [CI_GATE, "--repo", dir, "--plan", "--json"], { encoding: "utf8" });
    assert.equal(res.status, 0, res.stderr);
    let plan = JSON.parse(res.stdout);
    assert.equal(plan.tier, "full");
    assert.deepEqual(plan.routes, { docker: true, console: true });

    // Empty paths -> full + all routes true.
    res = spawnSync(process.execPath, [CI_GATE, "--repo", dir, "--plan", "--paths", "", "--json"], {
      encoding: "utf8",
    });
    assert.equal(res.status, 0, res.stderr);
    plan = JSON.parse(res.stdout);
    assert.equal(plan.tier, "full");
    assert.equal(plan.reason, "empty_diff");

    // Console route activation without docker.
    res = spawnSync(
      process.execPath,
      [CI_GATE, "--repo", dir, "--plan", "--paths", "services/console/src/App.tsx", "--json"],
      { encoding: "utf8" },
    );
    assert.equal(res.status, 0, res.stderr);
    plan = JSON.parse(res.stdout);
    assert.equal(plan.tier, "full");
    assert.deepEqual(plan.routes, { docker: false, console: true });

    // Zero docs test selection -> escalate to full tier fail-closed, with pure JSON on stdout!
    writeFileSync(join(dir, "tests", "test_docs_guard.py"), "# no doc literal\n");
    res = spawnSync(
      process.execPath,
      [CI_GATE, "--repo", dir, "--plan", "--paths", "docs/guide.md", "--json"],
      { encoding: "utf8" },
    );
    assert.equal(res.status, 0, res.stderr);
    assert.match(res.stderr, /::warning::/);
    plan = JSON.parse(res.stdout);
    assert.equal(plan.tier, "full");
    assert.equal(plan.reason, "empty_docs_test_selection");
    assert.equal(plan.floor, 100);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("plan evaluates routes on docs PRs and handles quoted git filenames via -z", () => {
  const cfg = defaultCiGateConfig();
  cfg.ci_gate.routes.docs_build = ["docs/**"];
  const dir = makeRepo(cfg);
  try {
    // Docs-only PR still activates a route matching docs/**.
    let res = spawnSync(
      process.execPath,
      [CI_GATE, "--repo", dir, "--plan", "--paths", "docs/guide.md", "--json"],
      { encoding: "utf8" },
    );
    assert.equal(res.status, 0, res.stderr);
    let plan = JSON.parse(res.stdout);
    assert.equal(plan.tier, "docs");
    assert.equal(plan.routes.docs_build, true);
    assert.equal(plan.routes.docker, false);

    // Git filename containing literal double quotes must still match services/console/**.
    const base = git(dir, ["rev-parse", "HEAD"]);
    git(dir, ["checkout", "-b", "feat/quoted-path"]);
    mkdirSync(join(dir, "services", "console"), { recursive: true });
    const quotedFile = 'services/console/what-"new".ts';
    writeFileSync(join(dir, quotedFile), "export const x = 1;\n");
    git(dir, ["add", quotedFile]);
    git(dir, ["commit", "-m", "feat: quoted filename"]);
    const head = git(dir, ["rev-parse", "HEAD"]);

    res = spawnSync(
      process.execPath,
      [CI_GATE, "--repo", dir, "--plan", "--base", base, "--head", head, "--json"],
      { encoding: "utf8" },
    );
    assert.equal(res.status, 0, res.stderr);
    plan = JSON.parse(res.stdout);
    assert.equal(plan.tier, "full");
    assert.equal(plan.routes.console, true);
    assert.ok(plan.changed.includes(quotedFile));
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("shard-files partitions all tests disjointly with LPT load balance and supports docs tier", () => {
  const dir = makeRepo();
  try {
    const shards = [];
    for (let i = 1; i <= 3; i += 1) {
      const res = spawnSync(
        process.execPath,
        [CI_GATE, "--repo", dir, "--shard-files", "--shard", `${i}/3`, "--tier", "full", "--json"],
        { encoding: "utf8" },
      );
      assert.equal(res.status, 0, res.stderr);
      shards.push(JSON.parse(res.stdout));
    }
    const union = new Set();
    for (const s of shards) {
      for (const f of s.files) {
        assert.equal(union.has(f), false, `duplicate test file across shards: ${f}`);
        union.add(f);
      }
    }
    assert.equal(union.size, 7);
    // Heavy files 80, 70, 65 must each land in distinct shards!
    const shardOf = (name) => shards.findIndex((s) => s.files.includes(name));
    assert.equal(new Set([shardOf("tests/test_heavy_a.py"), shardOf("tests/test_heavy_b.py"), shardOf("tests/test_heavy_c.py")]).size, 3);

    // Docs tier selects only doc-referencing tests into shard 1/1.
    const docsRes = spawnSync(
      process.execPath,
      [CI_GATE, "--repo", dir, "--shard-files", "--shard", "1/1", "--tier", "docs", "--json"],
      { encoding: "utf8" },
    );
    assert.equal(docsRes.status, 0, docsRes.stderr);
    const docsShard = JSON.parse(docsRes.stdout);
    assert.deepEqual(docsShard.files, ["tests/test_docs_guard.py"]);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("verify-junit aggregates multi-shard reports and fails closed on floor, skip, failure, upstream, or corruption", () => {
  const dir = mkdtempSync(join(tmpdir(), "fleet-junit-"));
  try {
    const reports = join(dir, "reports");
    mkdirSync(reports, { recursive: true });
    const summary = join(dir, "summary.md");
    writeFileSync(
      join(reports, "pytest-shard-1.xml"),
      '<testsuites><testsuite name="s1"><testcase name="a"/><testcase name="b"></testcase></testsuite></testsuites>',
    );
    writeFileSync(
      join(reports, "pytest-shard-2.xml"),
      '<testsuite name="s2"><testcase name="c"/><testcase name="d"><skipped message="env"/></testcase></testsuite>',
    );

    // Aggregated: passed=3, skipped=1, failed=0 -> passes floor=3, max_skipped=2.
    let res = spawnSync(
      process.execPath,
      [
        CI_GATE,
        "--verify-junit",
        "--tier",
        "full",
        "--floor",
        "3",
        "--max-skipped",
        "2",
        "--upstream-ok",
        "true",
        "--summary-path",
        summary,
        reports,
      ],
      { encoding: "utf8" },
    );
    assert.equal(res.status, 0, res.stderr || res.stdout);
    assert.match(res.stdout, /passed=3 skipped=1 failed=0 reports=2/);
    assert.match(readFileSync(summary, "utf8"), /CI Gate Summary/);

    // Floor violation fails closed.
    res = spawnSync(
      process.execPath,
      [CI_GATE, "--verify-junit", "--tier", "full", "--floor", "4", "--max-skipped", "2", reports],
      { encoding: "utf8" },
    );
    assert.notEqual(res.status, 0);
    assert.match(res.stderr, /passed=3 < floor=4/);

    // Upstream job failure fails closed even when partial XML passes!
    res = spawnSync(
      process.execPath,
      [
        CI_GATE,
        "--verify-junit",
        "--tier",
        "full",
        "--floor",
        "1",
        "--max-skipped",
        "2",
        "--upstream-ok",
        "false",
        reports,
      ],
      { encoding: "utf8" },
    );
    assert.notEqual(res.status, 0);
    assert.match(res.stderr, /upstream_ok=false/);

    // Skipped exceeding max_skipped fails closed.
    res = spawnSync(
      process.execPath,
      [CI_GATE, "--verify-junit", "--tier", "full", "--floor", "1", "--max-skipped", "0", reports],
      { encoding: "utf8" },
    );
    assert.notEqual(res.status, 0);
    assert.match(res.stderr, /skipped=1 > max_skipped=0/);

    // Failure tag fails closed.
    writeFileSync(
      join(reports, "pytest-shard-3.xml"),
      '<testsuite><testcase name="bad"><failure message="boom">trace</failure></testcase></testsuite>',
    );
    res = spawnSync(
      process.execPath,
      [CI_GATE, "--verify-junit", "--tier", "full", "--floor", "1", "--max-skipped", "5", reports],
      { encoding: "utf8" },
    );
    assert.notEqual(res.status, 0);
    assert.match(res.stderr, /failed=1/);

    // Malformed / truncated XML fails closed; quoted '>' in attributes parses cleanly.
    assert.throws(() => parseJunitXml("not xml", "bad.xml"), /missing <testsuite/);
    assert.throws(() => parseJunitXml("<testsuite><testcase name='x'></testsuite>", "trunc.xml"), /unexpected <\/testsuite>/);
    assert.throws(
      () => parseJunitXml('<testsuites><testsuite><testcase name="ok"/></testsuite>', "unclosed-wrapper.xml"),
      /unclosed <testsuites>/,
    );
    assert.throws(
      () => parseJunitXml('<testsuite><testcase name="a"><failure></testcase></failure></testsuite>', "nested.xml"),
      /unexpected <\/testcase>/,
    );
    assert.throws(
      () => parseJunitXml('<testsuite><testcase name="a" <testcase name="b"/></testsuite>', "unterminated.xml"),
      /unexpected '<' inside tag/,
    );
    const nestedFail = parseJunitXml(
      '<testsuite><testcase name="wrapped"><wrapper><failure message="x"/></wrapper></testcase></testsuite>',
      "wrapped.xml",
    );
    assert.deepEqual(nestedFail, { label: "wrapped.xml", total: 1, passed: 0, skipped: 0, failed: 1 });
    const quotedGt = parseJunitXml(
      '<testsuites><testsuite><testcase name="a > b"/><testcase name="c > d"><skipped/></testcase></testsuite></testsuites>',
      "quoted.xml",
    );
    assert.deepEqual(quotedGt, { label: "quoted.xml", total: 2, passed: 1, skipped: 1, failed: 0 });

    // Missing shard report count fails closed when --expected-reports is supplied.
    res = spawnSync(
      process.execPath,
      [
        CI_GATE,
        "--verify-junit",
        "--tier",
        "full",
        "--floor",
        "1",
        "--max-skipped",
        "5",
        "--expected-reports",
        "4",
        reports,
      ],
      { encoding: "utf8" },
    );
    assert.notEqual(res.status, 0);
    assert.match(res.stderr, /reports=3 < expected_reports=4/);

    // Missing explicitly named report path fails closed even when sibling report passes.
    res = spawnSync(
      process.execPath,
      [
        CI_GATE,
        "--verify-junit",
        "--tier",
        "full",
        "--floor",
        "1",
        "--max-skipped",
        "5",
        join(reports, "pytest-shard-1.xml"),
        join(reports, "does-not-exist.xml"),
      ],
      { encoding: "utf8" },
    );
    assert.notEqual(res.status, 0);
    assert.match(res.stderr, /missing report path: .*does-not-exist\.xml/);

    // Malformed threshold overrides ("5,700", "ten", "-1") must fail closed.
    for (const badOverride of [
      ["--floor", "5,700"],
      ["--floor", "ten"],
      ["--max-skipped", "-1"],
      ["--max-skipped", "ten"],
    ]) {
      res = spawnSync(
        process.execPath,
        [CI_GATE, "--verify-junit", "--tier", "full", ...badOverride, join(reports, "pytest-shard-1.xml")],
        { encoding: "utf8" },
      );
      assert.notEqual(res.status, 0, `expected failure for ${badOverride.join(" ")}`);
      assert.match(res.stderr, /non-negative integer/);
    }
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
