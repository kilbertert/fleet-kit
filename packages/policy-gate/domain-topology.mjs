#!/usr/bin/env node
/**
 * fleet-kit deterministic orthogonal domain topology & write-scope gate.
 *
 * Reads optional `domain_topology` from `.fleet-kit.json`:
 *   {
 *     "schema": "fleet.config/v1",
 *     "fleet_kit_ref": "v1",
 *     "consensus_compatibility": ">=1.0.0 <2.0.0",
 *     "domain_topology": {
 *       "require_full_coverage": true,
 *       "kernel_domains": ["L0"],
 *       "verifier_domains": ["V1"],
 *       "serial_paths": ["VERSION", "RELEASE-NOTES.md"],
 *       "domains": {
 *         "L0": { "role": "kernel", "summary": "...", "globs": [...], "exclude": [...], "verify": [...] }
 *       }
 *     }
 *   }
 *
 * Modes:
 *   --self-check                              Validate schema + disjoint full-tree coverage (fail-closed)
 *   --summary                                 Print Markdown domain table + serial hotspots from config
 *   --classify [--base <ref>] [--committed-only] [--paths <csv>] [--json]
 *                                             Classify changed files into domains & dispatch mode (exit 0)
 *   --enforce --allow <D1,D2> [--allow-serial] [--base <ref>] [--committed-only]
 *                                             Fail-closed write-scope guard for parallel worktrees
 */
import { execFileSync } from "node:child_process";
import { existsSync, readFileSync } from "node:fs";
import { join, resolve } from "node:path";

const VALID_ROLES = new Set(["kernel", "stream", "platform", "verifier"]);
const DOMAIN_ID_RE = /^[A-Za-z0-9_-]+$/;

const argv = process.argv.slice(2);

function hasFlag(name) {
  return argv.includes(name);
}

function getFlag(name) {
  const idx = argv.indexOf(name);
  if (idx === -1) return undefined;
  const val = argv[idx + 1];
  return val !== undefined && !val.startsWith("--") ? val : "";
}

function printUsage(stream = process.stdout) {
  stream.write(
    [
      "Usage: fleet-domain-topology <mode> [options]",
      "",
      "Modes:",
      "  --self-check                       Validate domain_topology schema and disjoint full-tree coverage",
      "  --summary                          Render Markdown ownership table and serial_paths from config",
      "  --classify [--base <ref>] [--committed-only] [--paths <csv>] [--json]",
      "                                     Classify changed paths into domains and dispatch mode",
      "  --enforce --allow <D1,D2,...> [--allow-serial] [--base <ref>] [--committed-only]",
      "                                     Fail-closed write-scope gate for parallel worktrees",
      "",
      "Common options:",
      "  --repo <dir>                       Target repository root (default: FLEET_REPO_ROOT or cwd)",
      "  --config <rel>                     Config file path relative to repo root (default: .fleet-kit.json)",
      "",
    ].join("\n"),
  );
}

if (hasFlag("--help") || hasFlag("-h")) {
  printUsage(process.stdout);
  process.exit(0);
}

const repoRoot = resolve(getFlag("--repo") ?? process.env.FLEET_REPO_ROOT ?? process.cwd());
const configRel = getFlag("--config") ?? ".fleet-kit.json";
const configPath = join(repoRoot, configRel);

const MODE_SELF_CHECK = hasFlag("--self-check");
const MODE_SUMMARY = hasFlag("--summary");
const MODE_CLASSIFY = hasFlag("--classify");
const MODE_ENFORCE = hasFlag("--enforce");
const modeCount = [MODE_SELF_CHECK, MODE_SUMMARY, MODE_CLASSIFY, MODE_ENFORCE].filter(Boolean).length;

if (modeCount !== 1) {
  console.error("domain-topology: specify exactly one mode (--self-check | --summary | --classify | --enforce)");
  printUsage(process.stderr);
  process.exit(2);
}

function git(args, { allowFail = false } = {}) {
  try {
    return execFileSync("git", ["-c", "core.quotepath=off", ...args], {
      cwd: repoRoot,
      encoding: "utf8",
      stdio: ["ignore", "pipe", "pipe"],
      maxBuffer: 64 * 1024 * 1024,
    });
  } catch (err) {
    if (allowFail) return null;
    const detail = String(err.stderr || err.message || "").trim();
    throw new Error(`git ${args.join(" ")} failed: ${detail}`);
  }
}

export function globToRegExp(pattern) {
  if (typeof pattern !== "string" || !pattern.trim()) {
    throw new Error(`invalid glob pattern: ${JSON.stringify(pattern)}`);
  }
  const normalized = pattern.trim().replace(/^\.\//, "");
  let re = "^";
  for (let i = 0; i < normalized.length; ) {
    if (normalized.slice(i, i + 3) === "**/") {
      re += "(?:.+/)?";
      i += 3;
    } else if (normalized.slice(i, i + 3) === "/**") {
      re += "(?:/.*)?";
      i += 3;
    } else if (normalized.slice(i, i + 2) === "**") {
      re += ".*";
      i += 2;
    } else if (normalized[i] === "*") {
      re += "[^/]*";
      i += 1;
    } else if (normalized[i] === "?") {
      re += "[^/]";
      i += 1;
    } else {
      re += normalized[i].replace(/[.+^${}()|[\]\\]/g, "\\$&");
      i += 1;
    }
  }
  re += "$";
  return new RegExp(re);
}

function loadTopology() {
  if (!existsSync(configPath)) {
    return null;
  }
  let config;
  try {
    config = JSON.parse(readFileSync(configPath, "utf8"));
  } catch (err) {
    console.error(`domain-topology: failed to parse ${configRel}: ${err.message}`);
    process.exit(1);
  }
  if (config.domain_topology === undefined) {
    return null;
  }
  const topo = config.domain_topology;
  if (!topo || typeof topo !== "object" || Array.isArray(topo)) {
    console.error(`domain-topology: "domain_topology" in ${configRel} must be an object`);
    process.exit(1);
  }
  if (!topo.domains || typeof topo.domains !== "object" || Array.isArray(topo.domains)) {
    console.error(`domain-topology: "domain_topology.domains" must be a non-empty object`);
    process.exit(1);
  }
  const domainIds = Object.keys(topo.domains);
  if (domainIds.length === 0) {
    console.error(`domain-topology: "domain_topology.domains" must declare at least one domain`);
    process.exit(1);
  }

  const compiledDomains = [];
  const domainMap = new Map();

  for (const id of domainIds) {
    if (!DOMAIN_ID_RE.test(id)) {
      console.error(`domain-topology: invalid domain id ${JSON.stringify(id)} (expected ${DOMAIN_ID_RE})`);
      process.exit(1);
    }
    const spec = topo.domains[id];
    if (!spec || typeof spec !== "object" || Array.isArray(spec)) {
      console.error(`domain-topology: domain ${id} must be an object`);
      process.exit(1);
    }
    if (!VALID_ROLES.has(spec.role)) {
      console.error(
        `domain-topology: domain ${id} has invalid role ${JSON.stringify(spec.role)} (expected one of ${[...VALID_ROLES].join(", ")})`,
      );
      process.exit(1);
    }
    if (typeof spec.summary !== "string" || !spec.summary.trim()) {
      console.error(`domain-topology: domain ${id} must declare a non-empty string "summary"`);
      process.exit(1);
    }
    if (!Array.isArray(spec.globs) || spec.globs.length === 0) {
      console.error(`domain-topology: domain ${id} must declare a non-empty array "globs"`);
      process.exit(1);
    }
    const excludeList = spec.exclude ?? [];
    if (!Array.isArray(excludeList)) {
      console.error(`domain-topology: domain ${id} "exclude" must be an array`);
      process.exit(1);
    }
    const verifyList = spec.verify ?? [];
    if (!Array.isArray(verifyList) || verifyList.some((v) => typeof v !== "string" || !v.trim())) {
      console.error(`domain-topology: domain ${id} "verify" must be an array of non-empty strings`);
      process.exit(1);
    }

    let includeRes;
    let excludeRes;
    try {
      includeRes = spec.globs.map(globToRegExp);
      excludeRes = excludeList.map(globToRegExp);
    } catch (err) {
      console.error(`domain-topology: domain ${id} has ${err.message}`);
      process.exit(1);
    }

    const entry = {
      id,
      role: spec.role,
      summary: spec.summary.trim(),
      globs: spec.globs,
      exclude: excludeList,
      verify: verifyList,
      includeRes,
      excludeRes,
    };
    compiledDomains.push(entry);
    domainMap.set(id, entry);
  }

  const kernelList =
    topo.kernel_domains !== undefined
      ? topo.kernel_domains
      : compiledDomains.filter((d) => d.role === "kernel").map((d) => d.id);
  if (!Array.isArray(kernelList) || kernelList.some((id) => !domainMap.has(id))) {
    console.error(`domain-topology: "kernel_domains" must reference declared domain IDs`);
    process.exit(1);
  }

  const verifierList =
    topo.verifier_domains !== undefined
      ? topo.verifier_domains
      : compiledDomains.filter((d) => d.role === "verifier").map((d) => d.id);
  if (!Array.isArray(verifierList) || verifierList.some((id) => !domainMap.has(id))) {
    console.error(`domain-topology: "verifier_domains" must reference declared domain IDs`);
    process.exit(1);
  }

  const serialPaths = topo.serial_paths ?? [];
  if (!Array.isArray(serialPaths)) {
    console.error(`domain-topology: "serial_paths" must be an array of paths or globs`);
    process.exit(1);
  }
  let serialRes;
  try {
    serialRes = serialPaths.map(globToRegExp);
  } catch (err) {
    console.error(`domain-topology: "serial_paths" has ${err.message}`);
    process.exit(1);
  }

  const requireFullCoverage = topo.require_full_coverage !== undefined ? Boolean(topo.require_full_coverage) : true;

  return {
    requireFullCoverage,
    domains: compiledDomains,
    domainMap,
    kernelDomains: new Set(kernelList),
    verifierDomains: new Set(verifierList),
    serialPaths,
    serialRes,
  };
}

function matchDomains(topo, filePath) {
  const normalized = filePath.replace(/^\.\//, "");
  const hits = [];
  for (const d of topo.domains) {
    if (d.includeRes.some((r) => r.test(normalized)) && !d.excludeRes.some((r) => r.test(normalized))) {
      hits.push(d.id);
    }
  }
  return hits;
}

function isSerialPath(topo, filePath) {
  const normalized = filePath.replace(/^\.\//, "");
  return topo.serialRes.some((r) => r.test(normalized));
}

function listTrackedFiles() {
  const raw = git(["ls-files", "-z"]);
  return raw.split("\0").filter(Boolean);
}

function listWorkingTreeChanges() {
  const raw = git(["status", "--porcelain=v1", "-z", "-uall"]);
  const tokens = raw.split("\0");
  const paths = new Set();
  for (let i = 0; i < tokens.length; i += 1) {
    const entry = tokens[i];
    if (!entry) continue;
    const x = entry[0];
    const y = entry[1];
    const p1 = entry.slice(3);
    if (p1) paths.add(p1);
    if (x === "R" || x === "C" || y === "R" || y === "C") {
      i += 1;
      const p2 = tokens[i];
      if (p2) paths.add(p2);
    }
  }
  return [...paths];
}

function defaultBaseCandidates() {
  const seen = new Set();
  const list = [];
  const add = (ref) => {
    const trimmed = (ref || "").trim();
    if (trimmed && !seen.has(trimmed)) {
      seen.add(trimmed);
      list.push(trimmed);
    }
  };
  const originHead = git(["symbolic-ref", "--short", "refs/remotes/origin/HEAD"], { allowFail: true });
  add(originHead);
  const policyDefault = git(["config", "--local", "--get", "serverPolicy.defaultBranch"], { allowFail: true });
  if (policyDefault && policyDefault.trim()) {
    add(`origin/${policyDefault.trim()}`);
    add(policyDefault.trim());
  }
  add("origin/main");
  add("main");
  add("origin/master");
  add("master");
  return list;
}

function collectChangedFiles({ requireBase = false } = {}) {
  const explicitPaths = getFlag("--paths");
  if (explicitPaths !== undefined) {
    return explicitPaths
      .split(",")
      .map((p) => p.trim())
      .filter(Boolean)
      .sort();
  }

  const committedOnly = hasFlag("--committed-only");
  const explicitBase = getFlag("--base");
  const changed = new Set();

  if (explicitBase !== undefined) {
    if (!explicitBase.trim()) {
      console.error("domain-topology: --base requires a non-empty git ref");
      process.exit(1);
    }
    const mergeBase = git(["merge-base", explicitBase, "HEAD"], { allowFail: true });
    if (mergeBase === null) {
      console.error(`domain-topology: cannot resolve merge-base for --base ${JSON.stringify(explicitBase)}`);
      process.exit(1);
    }
    const diffOut = git(["diff", "--no-renames", "--name-only", "-z", `${mergeBase.trim()}..HEAD`]);
    for (const p of diffOut.split("\0").filter(Boolean)) changed.add(p);
  } else {
    let mergeBase = null;
    for (const candidate of defaultBaseCandidates()) {
      const mb = git(["merge-base", candidate, "HEAD"], { allowFail: true });
      if (mb !== null) {
        mergeBase = mb.trim();
        break;
      }
    }
    if (mergeBase) {
      const diffOut = git(["diff", "--no-renames", "--name-only", "-z", `${mergeBase}..HEAD`]);
      for (const p of diffOut.split("\0").filter(Boolean)) changed.add(p);
    } else if (requireBase) {
      console.error(
        "domain-topology: cannot resolve default branch merge-base for --enforce; pass --base <ref> explicitly",
      );
      process.exit(1);
    }
  }

  if (!committedOnly) {
    for (const p of listWorkingTreeChanges()) changed.add(p);
  }

  return [...changed].sort();
}

const topo = loadTopology();
if (!topo) {
  if (MODE_SELF_CHECK || MODE_CLASSIFY) {
    console.log(`domain-topology: skipped (no domain_topology in ${configRel})`);
    process.exit(0);
  }
  console.error(`domain-topology: "domain_topology" is not configured in ${configRel}`);
  process.exit(1);
}

if (MODE_SELF_CHECK) {
  const files = listTrackedFiles();
  const counts = Object.fromEntries(topo.domains.map((d) => [d.id, 0]));
  const orphans = [];
  const overlaps = [];

  for (const f of files) {
    const hits = matchDomains(topo, f);
    if (hits.length === 0) {
      orphans.push(f);
    } else if (hits.length > 1) {
      overlaps.push({ file: f, domains: hits });
    } else {
      counts[hits[0]] += 1;
    }
  }

  let failed = false;
  if (topo.requireFullCoverage && orphans.length > 0) {
    failed = true;
    console.error(`domain-topology: ${orphans.length} tracked file(s) are not owned by any domain:`);
    for (const f of orphans.slice(0, 30)) console.error(`  orphan: ${f}`);
    if (orphans.length > 30) console.error(`  ... and ${orphans.length - 30} more`);
  }
  if (overlaps.length > 0) {
    failed = true;
    console.error(`domain-topology: ${overlaps.length} tracked file(s) match multiple domains (add exclude or narrow globs):`);
    for (const { file, domains } of overlaps.slice(0, 30)) {
      console.error(`  overlap: ${file} -> [${domains.join(", ")}]`);
    }
    if (overlaps.length > 30) console.error(`  ... and ${overlaps.length - 30} more`);
  }
  if (failed) process.exit(1);

  const tally = topo.domains.map((d) => `${d.id}=${counts[d.id]}`).join(", ");
  console.log(`domain-topology: self-check ok (${files.length} tracked files across ${topo.domains.length} domains: ${tally})`);
  process.exit(0);
}

if (MODE_SUMMARY) {
  const files = listTrackedFiles();
  const counts = Object.fromEntries(topo.domains.map((d) => [d.id, 0]));
  for (const f of files) {
    const hits = matchDomains(topo, f);
    if (hits.length === 1) counts[hits[0]] += 1;
  }

  console.log("| Domain | Role | Tracked Files | Summary | Default Verification |");
  console.log("| :--- | :--- | ---: | :--- | :--- |");
  for (const d of topo.domains) {
    const verifyCell = d.verify.length ? d.verify.map((v) => `\`${v}\``).join("<br>") : "—";
    console.log(`| \`${d.id}\` | ${d.role} | ${counts[d.id]} | ${d.summary} | ${verifyCell} |`);
  }
  if (topo.serialPaths.length > 0) {
    console.log(`\nSerial hotspot paths (single-writer): ${topo.serialPaths.map((p) => `\`${p}\``).join(", ")}`);
  }
  process.exit(0);
}

if (MODE_CLASSIFY) {
  const changed = collectChangedFiles();
  const byDomain = new Map();
  const unmapped = [];
  const overlaps = [];
  const touchedSerial = [];

  for (const f of changed) {
    const hits = matchDomains(topo, f);
    if (hits.length === 0) {
      unmapped.push(f);
    } else {
      if (hits.length > 1) overlaps.push({ file: f, domains: hits });
      for (const id of hits) {
        if (!byDomain.has(id)) byDomain.set(id, []);
        byDomain.get(id).push(f);
      }
    }
    if (isSerialPath(topo, f)) touchedSerial.push(f);
  }

  const touchedDomains = topo.domains.map((d) => d.id).filter((id) => byDomain.has(id));
  const touchedKernel = touchedDomains.some((id) => topo.kernelDomains.has(id));
  const nonVerifier = touchedDomains.filter((id) => !topo.verifierDomains.has(id));
  const nonKernelNonVerifier = nonVerifier.filter((id) => !topo.kernelDomains.has(id));
  const dispatchMode =
    nonVerifier.length >= 2 || (touchedKernel && nonKernelNonVerifier.length >= 1) ? "four-wave" : "single-session";

  const verifySet = new Set();
  for (const id of touchedDomains) {
    for (const cmd of topo.domainMap.get(id).verify) verifySet.add(cmd);
  }

  const result = {
    changed_count: changed.length,
    touched_domains: touchedDomains,
    counts: Object.fromEntries(touchedDomains.map((id) => [id, byDomain.get(id).length])),
    touched_kernel: touchedKernel,
    kernel_contract_advisory: touchedKernel && dispatchMode === "single-session",
    touched_serial: touchedSerial,
    unmapped,
    overlaps,
    dispatch_mode: dispatchMode,
    recommended_verify: [...verifySet],
  };

  if (hasFlag("--json")) {
    console.log(JSON.stringify(result, null, 2));
  } else {
    const domainSummary = touchedDomains.length
      ? touchedDomains.map((id) => `${id}(${byDomain.get(id).length})`).join(", ")
      : "none";
    console.log(
      `domain-topology: classify (${changed.length} file(s)) -> domains=[${domainSummary}] kernel=${touchedKernel} serial=${touchedSerial.length} dispatch=${dispatchMode}`,
    );
    if (result.kernel_contract_advisory) {
      console.log(
        "  advisory: kernel domain touched; if downstream contracts/schemas change, merge this PR first as Wave 0 before parallel waves",
      );
    }
    if (touchedSerial.length > 0) {
      console.log(`  serial hotspots touched: ${touchedSerial.join(", ")}`);
    }
    if (unmapped.length > 0) {
      console.log(`  unmapped files: ${unmapped.join(", ")}`);
    }
    if (result.recommended_verify.length > 0) {
      console.log("  recommended verify:");
      for (const cmd of result.recommended_verify) console.log(`    - ${cmd}`);
    }
  }
  process.exit(0);
}

if (MODE_ENFORCE) {
  const allowRaw = getFlag("--allow");
  if (!allowRaw || !allowRaw.trim()) {
    console.error("domain-topology: --enforce requires --allow <D1,D2,...>");
    process.exit(2);
  }
  const allowIds = allowRaw
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);
  for (const id of allowIds) {
    if (!topo.domainMap.has(id)) {
      console.error(
        `domain-topology: unknown domain ${JSON.stringify(id)} in --allow (valid: ${topo.domains.map((d) => d.id).join(", ")})`,
      );
      process.exit(2);
    }
  }
  const allowSet = new Set(allowIds);
  const allowSerial = hasFlag("--allow-serial");
  const changed = collectChangedFiles({ requireBase: true });

  const violations = [];
  for (const f of changed) {
    const hits = matchDomains(topo, f);
    if (hits.length === 0) {
      violations.push(`unmapped file outside declared domains: ${f}`);
      continue;
    }
    const outside = hits.filter((id) => !allowSet.has(id));
    if (outside.length > 0) {
      violations.push(`out-of-scope write: ${f} belongs to [${hits.join(", ")}] (allowed: [${allowIds.join(", ")}])`);
    }
    if (!allowSerial && isSerialPath(topo, f)) {
      violations.push(`serial hotspot write blocked (pass --allow-serial only in serial closeout/release PRs): ${f}`);
    }
  }

  if (violations.length > 0) {
    console.error(`domain-topology: enforce failed with ${violations.length} violation(s):`);
    for (const v of violations) console.error(`  - ${v}`);
    process.exit(1);
  }

  console.log(`domain-topology: enforce ok (${changed.length} changed file(s) within [${allowIds.join(", ")}])`);
  process.exit(0);
}
