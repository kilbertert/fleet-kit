#!/usr/bin/env node
/**
 * fleet-kit deterministic CI tier planner, LPT test sharder, and JUnit gate.
 *
 * Reads optional `ci_gate` from `.fleet-kit.json`:
 *   {
 *     "schema": "fleet.config/v1",
 *     "fleet_kit_ref": "v1",
 *     "consensus_compatibility": ">=1.0.0 <2.0.0",
 *     "ci_gate": {
 *       "docs_globs": ["docs/**\/*.md", "*.md", "llmdoc/**\/*.mdx", ".spec/**"],
 *       "docs_test_pattern": "docs/|README\\.md",
 *       "routes": {
 *         "docker": ["deploy/dify**"],
 *         "console": ["services/aiops-console/**"]
 *       },
 *       "sharding": {
 *         "shards": 3,
 *         "test_roots": ["tests"],
 *         "include": "test_*.py",
 *         "weights": { "tests/slow.py": 80 }
 *       },
 *       "junit_gate": {
 *         "full_floor": 4000,
 *         "docs_floor": 400,
 *         "max_skipped": 10
 *       }
 *     }
 *   }
 *
 * Modes:
 *   --self-check                                      Validate `ci_gate` schema in `.fleet-kit.json`
 *   --plan [--base <sha>] [--head <sha>] [--paths <csv>] [--github-output <file>] [--json]
 *                                                     Three-dot merge-base tier & route planner (fail-closed)
 *   --shard-files --shard <k>/<n> [--tier <full|docs>] [--output-file <file>] [--github-output <file>]
 *                                                     Deterministic LPT balanced test file sharding
 *   --verify-junit --tier <full|docs> [--floor <n>] [--max-skipped <n>] [--upstream-ok <true|false>] <path...>
 *                                                     Aggregate JUnit XML reports and enforce fail-closed floors
 */
import { execFileSync } from "node:child_process";
import {
  appendFileSync,
  existsSync,
  mkdirSync,
  readdirSync,
  readFileSync,
  realpathSync,
  statSync,
  writeFileSync,
} from "node:fs";
import { basename, dirname, join, relative, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const ROUTE_KEY_RE = /^[a-z][a-z0-9_]*$/;
const ALL_ZERO_SHA_RE = /^0{40,64}$/;
const IGNORED_DIRS = new Set([".git", "node_modules", "__pycache__", ".venv", ".pytest_cache", ".mypy_cache"]);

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

function normalizePosix(p) {
  return p.replace(/\\/g, "/").replace(/^\.\//, "");
}

function isPlainObject(val) {
  return Boolean(val) && typeof val === "object" && !Array.isArray(val);
}

export function validateCiGateConfig(raw, configRel = ".fleet-kit.json") {
  if (!isPlainObject(raw)) {
    throw new Error(`"ci_gate" in ${configRel} must be an object`);
  }

  const docsGlobs = raw.docs_globs ?? [];
  if (!Array.isArray(docsGlobs) || docsGlobs.some((g) => typeof g !== "string" || !g.trim())) {
    throw new Error(`"ci_gate.docs_globs" in ${configRel} must be an array of non-empty glob strings`);
  }
  for (const g of docsGlobs) globToRegExp(g);

  let docsTestPattern = "";
  if (raw.docs_test_pattern !== undefined && raw.docs_test_pattern !== null && raw.docs_test_pattern !== "") {
    if (typeof raw.docs_test_pattern !== "string") {
      throw new Error(`"ci_gate.docs_test_pattern" in ${configRel} must be a string`);
    }
    try {
      new RegExp(raw.docs_test_pattern);
    } catch (err) {
      throw new Error(`"ci_gate.docs_test_pattern" in ${configRel} is not a valid RegExp: ${err.message}`);
    }
    docsTestPattern = raw.docs_test_pattern;
  }

  const routesRaw = raw.routes ?? {};
  if (!isPlainObject(routesRaw)) {
    throw new Error(`"ci_gate.routes" in ${configRel} must be an object`);
  }
  const routes = {};
  for (const [key, globs] of Object.entries(routesRaw)) {
    if (!ROUTE_KEY_RE.test(key)) {
      throw new Error(`"ci_gate.routes.${key}" must match ${ROUTE_KEY_RE}`);
    }
    if (!Array.isArray(globs) || globs.length === 0 || globs.some((g) => typeof g !== "string" || !g.trim())) {
      throw new Error(`"ci_gate.routes.${key}" must be a non-empty array of glob strings`);
    }
    for (const g of globs) globToRegExp(g);
    routes[key] = globs;
  }

  const shardingRaw = raw.sharding ?? {};
  if (!isPlainObject(shardingRaw)) {
    throw new Error(`"ci_gate.sharding" in ${configRel} must be an object`);
  }
  const shards = shardingRaw.shards ?? 1;
  if (!Number.isInteger(shards) || shards < 1 || shards > 16) {
    throw new Error(`"ci_gate.sharding.shards" must be an integer between 1 and 16`);
  }
  const testRoots = shardingRaw.test_roots ?? ["tests"];
  if (!Array.isArray(testRoots) || testRoots.length === 0 || testRoots.some((r) => typeof r !== "string" || !r.trim())) {
    throw new Error(`"ci_gate.sharding.test_roots" must be a non-empty array of relative directory paths`);
  }
  const include = shardingRaw.include ?? "test_*.py";
  if (typeof include !== "string" || !include.trim()) {
    throw new Error(`"ci_gate.sharding.include" must be a non-empty glob string`);
  }
  globToRegExp(include);

  const weightsRaw = shardingRaw.weights ?? {};
  if (!isPlainObject(weightsRaw)) {
    throw new Error(`"ci_gate.sharding.weights" must be an object mapping file paths to positive numbers`);
  }
  const weights = {};
  for (const [k, v] of Object.entries(weightsRaw)) {
    if (typeof v !== "number" || !Number.isFinite(v) || v <= 0) {
      throw new Error(`"ci_gate.sharding.weights[${JSON.stringify(k)}]" must be a positive number`);
    }
    weights[normalizePosix(k)] = v;
  }

  const junitRaw = raw.junit_gate ?? {};
  if (!isPlainObject(junitRaw)) {
    throw new Error(`"ci_gate.junit_gate" in ${configRel} must be an object`);
  }
  const fullFloor = junitRaw.full_floor ?? 0;
  const docsFloor = junitRaw.docs_floor ?? 0;
  const maxSkipped = junitRaw.max_skipped ?? 10;
  for (const [field, value] of [
    ["full_floor", fullFloor],
    ["docs_floor", docsFloor],
    ["max_skipped", maxSkipped],
  ]) {
    if (!Number.isInteger(value) || value < 0) {
      throw new Error(`"ci_gate.junit_gate.${field}" must be a non-negative integer`);
    }
  }

  return {
    docs_globs: docsGlobs,
    docs_test_pattern: docsTestPattern,
    routes,
    sharding: {
      shards,
      test_roots: testRoots.map(normalizePosix),
      include: include.trim(),
      weights,
    },
    junit_gate: {
      full_floor: fullFloor,
      docs_floor: docsFloor,
      max_skipped: maxSkipped,
    },
  };
}

function loadCiGateConfig(repoRoot, configRel = ".fleet-kit.json", { required = false } = {}) {
  const configPath = join(repoRoot, configRel);
  if (!existsSync(configPath)) {
    if (required) {
      throw new Error(`config file not found: ${configRel}`);
    }
    return null;
  }
  let parsed;
  try {
    parsed = JSON.parse(readFileSync(configPath, "utf8"));
  } catch (err) {
    throw new Error(`failed to parse ${configRel}: ${err.message}`);
  }
  if (parsed.ci_gate === undefined) {
    if (required) {
      throw new Error(`"ci_gate" section missing in ${configRel}`);
    }
    return null;
  }
  return validateCiGateConfig(parsed.ci_gate, configRel);
}

function runGit(repoRoot, args, { allowFail = false } = {}) {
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

export function collectTestFiles(repoRoot, sharding) {
  const includeHasSlash = sharding.include.includes("/");
  const includeRe = globToRegExp(sharding.include);
  const found = new Set();

  function walk(absDir) {
    if (!existsSync(absDir)) return;
    let entries;
    try {
      entries = readdirSync(absDir, { withFileTypes: true });
    } catch {
      return;
    }
    for (const entry of entries) {
      if (IGNORED_DIRS.has(entry.name)) continue;
      const absPath = join(absDir, entry.name);
      if (entry.isDirectory()) {
        walk(absPath);
      } else if (entry.isFile()) {
        const relPath = normalizePosix(relative(repoRoot, absPath));
        const target = includeHasSlash ? relPath : entry.name;
        if (includeRe.test(target)) {
          found.add(relPath);
        }
      }
    }
  }

  for (const rootRel of sharding.test_roots) {
    const absRoot = resolve(repoRoot, rootRel);
    if (!existsSync(absRoot)) continue;
    const st = statSync(absRoot);
    if (st.isDirectory()) {
      walk(absRoot);
    } else if (st.isFile()) {
      found.add(normalizePosix(relative(repoRoot, absRoot)));
    }
  }

  return [...found].sort();
}

export function selectDocsTestFiles(repoRoot, config) {
  const allFiles = collectTestFiles(repoRoot, config.sharding);
  if (!config.docs_test_pattern) {
    return allFiles;
  }
  const re = new RegExp(config.docs_test_pattern);
  return allFiles.filter((relPath) => {
    try {
      const content = readFileSync(join(repoRoot, relPath), "utf8");
      return re.test(content);
    } catch {
      return false;
    }
  });
}

export function planCi({ repoRoot, config, base = "", head = "", pathsArg = undefined }) {
  const allShards = Array.from({ length: config.sharding.shards }, (_, i) => i + 1);
  const allRoutesTrue = Object.fromEntries(Object.keys(config.routes).map((k) => [k, true]));

  const fallbackFull = (reason, warning = "") => ({
    tier: "full",
    floor: config.junit_gate.full_floor,
    max_skipped: config.junit_gate.max_skipped,
    shards: allShards,
    total_shards: allShards.length,
    routes: { ...allRoutesTrue },
    changed: [],
    reason,
    warning,
  });

  let changed;
  if (pathsArg !== undefined) {
    changed = pathsArg
      .split(/[\r\n,]+/)
      .map((s) => normalizePosix(s.trim()))
      .filter(Boolean);
    if (changed.length === 0) {
      return fallbackFull("empty_diff");
    }
  } else {
    const cleanBase = String(base || "").trim();
    const cleanHead = String(head || "").trim();
    if (!cleanBase || !cleanHead || ALL_ZERO_SHA_RE.test(cleanBase) || ALL_ZERO_SHA_RE.test(cleanHead)) {
      return fallbackFull("missing_refs");
    }
    const mergeBaseRaw = runGit(repoRoot, ["merge-base", cleanBase, cleanHead], { allowFail: true });
    if (!mergeBaseRaw || !mergeBaseRaw.trim()) {
      return fallbackFull("unresolvable_merge_base", "ci-gate: could not resolve merge-base (shallow checkout?); falling back to full tier");
    }
    const mergeBase = mergeBaseRaw.trim();
    const diffRaw = runGit(repoRoot, ["diff", "--name-only", "--no-renames", "-z", mergeBase, cleanHead, "--"], {
      allowFail: true,
    });
    if (diffRaw === null) {
      return fallbackFull("git_diff_failed", "ci-gate: git diff failed; falling back to full tier");
    }
    changed = diffRaw.split("\0").filter(Boolean);
    if (changed.length === 0) {
      return fallbackFull("empty_diff");
    }
  }

  const computedRoutes = {};
  for (const [name, globs] of Object.entries(config.routes)) {
    const regexes = globs.map(globToRegExp);
    computedRoutes[name] = changed.some((file) => regexes.some((re) => re.test(file)));
  }

  const docsRegexes = config.docs_globs.map(globToRegExp);
  const allDocs = docsRegexes.length > 0 && changed.every((file) => docsRegexes.some((re) => re.test(file)));

  if (allDocs) {
    if (config.docs_test_pattern) {
      const matched = selectDocsTestFiles(repoRoot, config);
      if (matched.length === 0) {
        return {
          ...fallbackFull(
            "empty_docs_test_selection",
            "ci-gate: docs_test_pattern matched 0 test files; escalating to full tier",
          ),
          changed,
        };
      }
    }
    return {
      tier: "docs",
      floor: config.junit_gate.docs_floor,
      max_skipped: config.junit_gate.max_skipped,
      shards: [1],
      total_shards: 1,
      routes: computedRoutes,
      changed,
      reason: "docs_only",
      warning: "",
    };
  }

  return {
    tier: "full",
    floor: config.junit_gate.full_floor,
    max_skipped: config.junit_gate.max_skipped,
    shards: allShards,
    total_shards: allShards.length,
    routes: computedRoutes,
    changed,
    reason: "code_or_config_changed",
    warning: "",
  };
}

export function partitionShards({ repoRoot, config, shardIndex, totalShards, tier = "full" }) {
  if (!Number.isInteger(totalShards) || totalShards < 1) {
    throw new Error(`totalShards must be a positive integer (got ${totalShards})`);
  }
  if (!Number.isInteger(shardIndex) || shardIndex < 1 || shardIndex > totalShards) {
    throw new Error(`shardIndex must be between 1 and ${totalShards} (got ${shardIndex})`);
  }

  let warning = "";
  let files;
  if (tier === "docs" && config.docs_test_pattern) {
    files = selectDocsTestFiles(repoRoot, config);
    if (files.length === 0) {
      warning = "ci-gate: docs_test_pattern matched 0 files during sharding; falling back to full test list";
      files = collectTestFiles(repoRoot, config.sharding);
    }
  } else {
    files = collectTestFiles(repoRoot, config.sharding);
  }

  if (files.length === 0) {
    throw new Error(`ci-gate: 0 test files discovered under ${JSON.stringify(config.sharding.test_roots)}`);
  }

  const weighted = files.map((relPath) => {
    let weight = config.sharding.weights[relPath];
    if (weight === undefined) {
      const sizeBytes = statSync(join(repoRoot, relPath)).size;
      weight = Math.max(1, Math.ceil(sizeBytes / 4096));
    }
    return { relPath, weight };
  });

  // Deterministic LPT (Longest Processing Time first) greedy bin packing.
  weighted.sort((a, b) => (b.weight !== a.weight ? b.weight - a.weight : a.relPath < b.relPath ? -1 : a.relPath > b.relPath ? 1 : 0));

  const buckets = Array.from({ length: totalShards }, () => ({ load: 0, files: [] }));
  for (const item of weighted) {
    let targetIdx = 0;
    for (let i = 1; i < buckets.length; i += 1) {
      if (buckets[i].load < buckets[targetIdx].load) {
        targetIdx = i;
      }
    }
    buckets[targetIdx].files.push(item.relPath);
    buckets[targetIdx].load += item.weight;
  }

  const selected = buckets[shardIndex - 1].files.slice().sort();
  return {
    files: selected,
    load: buckets[shardIndex - 1].load,
    totalFiles: files.length,
    bucketLoads: buckets.map((b) => b.load),
    warning,
  };
}

export function parseJunitXml(xmlText, label = "<memory>") {
  const src = String(xmlText).replace(/^\uFEFF/, "");
  const len = src.length;
  let pos = 0;

  const stack = [];
  let rootName = "";
  let rootClosed = false;
  let total = 0;
  let passed = 0;
  let skipped = 0;
  let failed = 0;
  let activeCase = null;

  const findTagEnd = (startIdx, { allowNestedLt = false } = {}) => {
    let quote = "";
    for (let i = startIdx; i < len; i += 1) {
      const ch = src[i];
      if (quote) {
        if (ch === quote) quote = "";
      } else if (ch === '"' || ch === "'") {
        quote = ch;
      } else if (ch === "<" && !allowNestedLt) {
        throw new Error(`${label}: malformed XML (unexpected '<' inside tag at offset ${i})`);
      } else if (ch === ">") {
        return i;
      }
    }
    return -1;
  };

  while (pos < len) {
    const lt = src.indexOf("<", pos);
    if (lt === -1) {
      if (rootClosed && src.slice(pos).trim() !== "") {
        throw new Error(`${label}: unexpected trailing content after root element`);
      }
      break;
    }

    if (rootClosed && src.slice(pos, lt).trim() !== "") {
      throw new Error(`${label}: unexpected trailing text after root element`);
    }

    if (src.startsWith("<!--", lt)) {
      const end = src.indexOf("-->", lt + 4);
      if (end === -1) throw new Error(`${label}: malformed XML (unclosed comment)`);
      pos = end + 3;
      continue;
    }
    if (src.startsWith("<![CDATA[", lt)) {
      if (stack.length === 0) throw new Error(`${label}: malformed XML (CDATA outside root element)`);
      const end = src.indexOf("]]>", lt + 9);
      if (end === -1) throw new Error(`${label}: malformed XML (unclosed CDATA)`);
      pos = end + 3;
      continue;
    }
    if (src.startsWith("<?", lt)) {
      const end = src.indexOf("?>", lt + 2);
      if (end === -1) throw new Error(`${label}: malformed XML (unclosed processing instruction)`);
      pos = end + 2;
      continue;
    }
    if (src.startsWith("<!", lt)) {
      const end = findTagEnd(lt + 2, { allowNestedLt: true });
      if (end === -1) throw new Error(`${label}: malformed XML (unclosed declaration)`);
      pos = end + 1;
      continue;
    }

    const gt = findTagEnd(lt + 1);
    if (gt === -1) {
      throw new Error(`${label}: malformed XML (unclosed tag starting at offset ${lt})`);
    }
    const rawInside = src.slice(lt + 1, gt).trim();
    pos = gt + 1;

    if (!rawInside) {
      throw new Error(`${label}: malformed XML (empty tag <>)`);
    }

    if (rawInside.startsWith("/")) {
      const closeName = rawInside.slice(1).trim();
      if (!/^[A-Za-z_][\w:.-]*$/.test(closeName)) {
        throw new Error(`${label}: malformed XML (invalid closing tag </${closeName}>)`);
      }
      if (stack.length === 0 || stack[stack.length - 1] !== closeName) {
        const expected = stack.length ? `</${stack[stack.length - 1]}>` : "EOF";
        throw new Error(`${label}: malformed XML (unexpected </${closeName}>, expected ${expected})`);
      }
      stack.pop();
      if (closeName === "testcase" && activeCase) {
        total += 1;
        if (activeCase.failed) failed += 1;
        else if (activeCase.skipped) skipped += 1;
        else passed += 1;
        activeCase = null;
      }
      if (stack.length === 0) {
        rootClosed = true;
      }
      continue;
    }

    if (rootClosed) {
      throw new Error(`${label}: malformed XML (multiple root elements)`);
    }

    const selfClosing = rawInside.endsWith("/");
    const header = selfClosing ? rawInside.slice(0, -1).trim() : rawInside;
    const nameMatch = /^([A-Za-z_][\w:.-]*)(?:\s|$)/.exec(header);
    if (!nameMatch) {
      throw new Error(`${label}: malformed XML (invalid opening tag <${header.slice(0, 32)}>)`);
    }
    const tagName = nameMatch[1];

    if (!rootName) {
      if (tagName !== "testsuite" && tagName !== "testsuites") {
        throw new Error(`${label}: missing <testsuite> or <testsuites> root element (got <${tagName}>)`);
      }
      rootName = tagName;
    }

    if (tagName === "testcase") {
      if (activeCase) {
        throw new Error(`${label}: malformed XML (nested <testcase> inside <testcase>)`);
      }
      if (selfClosing) {
        total += 1;
        passed += 1;
      } else {
        activeCase = { failed: false, skipped: false };
      }
    } else if (activeCase) {
      if (tagName === "failure" || tagName === "error") {
        activeCase.failed = true;
      } else if (tagName === "skipped") {
        activeCase.skipped = true;
      }
    }

    if (!selfClosing) {
      stack.push(tagName);
    } else if (stack.length === 0) {
      rootClosed = true;
    }
  }

  if (!rootName) {
    throw new Error(`${label}: missing <testsuite> or <testsuites> root element`);
  }
  if (stack.length > 0) {
    throw new Error(`${label}: malformed XML (unclosed <${stack[stack.length - 1]}> element)`);
  }

  return { label, total, passed, skipped, failed };
}

function collectXmlFiles(paths) {
  const found = new Set();
  const missingPaths = [];

  function walk(absPath) {
    const st = statSync(absPath);
    if (st.isFile()) {
      if (absPath.endsWith(".xml")) found.add(absPath);
    } else if (st.isDirectory()) {
      for (const entry of readdirSync(absPath, { withFileTypes: true })) {
        const next = join(absPath, entry.name);
        if (entry.isDirectory()) walk(next);
        else if (entry.isFile() && entry.name.endsWith(".xml")) found.add(next);
      }
    }
  }

  for (const p of paths) {
    const absPath = resolve(p);
    if (!existsSync(absPath)) {
      missingPaths.push(p);
      continue;
    }
    walk(absPath);
  }
  return { xmlFiles: [...found].sort(), missingPaths };
}

export function verifyJunitReports({
  paths,
  tier,
  floor,
  maxSkipped,
  expectedReports = 1,
  upstreamOk = true,
  summaryPath = "",
}) {
  const { xmlFiles, missingPaths } = collectXmlFiles(paths);
  const perFile = [];
  const parseErrors = [];

  for (const file of xmlFiles) {
    try {
      const content = readFileSync(file, "utf8");
      perFile.push(parseJunitXml(content, basename(file)));
    } catch (err) {
      parseErrors.push(err.message);
    }
  }

  const totals = perFile.reduce(
    (acc, item) => ({
      total: acc.total + item.total,
      passed: acc.passed + item.passed,
      skipped: acc.skipped + item.skipped,
      failed: acc.failed + item.failed,
    }),
    { total: 0, passed: 0, skipped: 0, failed: 0 },
  );

  const reasons = [];
  if (!upstreamOk) {
    reasons.push("upstream CI job failed (upstream_ok=false)");
  }
  for (const missing of missingPaths) {
    reasons.push(`missing report path: ${missing}`);
  }
  if (xmlFiles.length === 0) {
    reasons.push("no JUnit XML report files found");
  } else if (xmlFiles.length < expectedReports) {
    reasons.push(`reports=${xmlFiles.length} < expected_reports=${expectedReports}`);
  }
  if (parseErrors.length > 0) {
    reasons.push(...parseErrors);
  }
  if (totals.failed > 0) {
    reasons.push(`failed=${totals.failed} (expected 0)`);
  }
  if (totals.passed < floor) {
    reasons.push(`passed=${totals.passed} < floor=${floor}`);
  }
  if (totals.skipped > maxSkipped) {
    reasons.push(`skipped=${totals.skipped} > max_skipped=${maxSkipped}`);
  }

  const ok = reasons.length === 0;
  const summaryLine = `tier=${tier} passed=${totals.passed} skipped=${totals.skipped} failed=${totals.failed} reports=${xmlFiles.length}`;

  if (summaryPath) {
    const lines = [
      `### CI Gate Summary (\`${tier}\`)`,
      "",
      `- Status: ${ok ? "PASSED" : "FAILED"} (\`upstream_ok=${upstreamOk}\`)`,
      `- Aggregated: \`${summaryLine}\` (policy: \`passed >= ${floor}\`, \`skipped <= ${maxSkipped}\`, \`failed == 0\`)`,
    ];
    if (perFile.length > 0) {
      lines.push("", "| Report | Passed | Skipped | Failed |", "| --- | ---: | ---: | ---: |");
      for (const r of perFile) {
        lines.push(`| \`${r.label}\` | ${r.passed} | ${r.skipped} | ${r.failed} |`);
      }
    }
    if (!ok) {
      lines.push("", "**Failure reasons:**", ...reasons.map((r) => `- ${r}`));
    }
    lines.push("");
    appendFileSync(summaryPath, `${lines.join("\n")}\n`, "utf8");
  }

  return { ok, summaryLine, totals, perFile, reasons };
}

function writeGithubOutputs(outputFile, entries) {
  const lines = Object.entries(entries).map(([k, v]) => `${k}=${v}`);
  appendFileSync(outputFile, `${lines.join("\n")}\n`, "utf8");
}

function printUsage(stream = process.stdout) {
  stream.write(
    [
      "Usage: fleet-ci-gate <mode> [options]",
      "",
      "Modes:",
      "  --self-check                                      Validate ci_gate schema in .fleet-kit.json",
      "  --plan [--base <sha>] [--head <sha>] [--paths <csv>] [--github-output <file>] [--json]",
      "                                                    Plan tier, active routes, and shard matrix",
      "  --shard-files --shard <k>/<n> [--tier <full|docs>] [--output-file <file>] [--github-output <file>]",
      "                                                    Partition test files via deterministic LPT balancing",
      "  --verify-junit --tier <full|docs> [--floor <n>] [--max-skipped <n>] [--upstream-ok <true|false>] <path...>",
      "                                                    Aggregate JUnit XML reports and enforce floors",
      "",
      "Common options:",
      "  --repo <dir>                                      Target repository root (default: FLEET_REPO_ROOT or cwd)",
      "  --config <rel>                                    Config path relative to repo root (default: .fleet-kit.json)",
      "",
    ].join("\n"),
  );
}

function runCli(argv) {
  const hasFlag = (name) => argv.includes(name);
  const getFlag = (name) => {
    const idx = argv.indexOf(name);
    if (idx === -1) return undefined;
    const val = argv[idx + 1];
    return val !== undefined && !val.startsWith("--") ? val : "";
  };

  if (hasFlag("--help") || hasFlag("-h")) {
    printUsage(process.stdout);
    process.exit(0);
  }

  const repoRoot = resolve(getFlag("--repo") ?? process.env.FLEET_REPO_ROOT ?? process.cwd());
  const configRel = getFlag("--config") ?? ".fleet-kit.json";

  const modes = [
    hasFlag("--self-check"),
    hasFlag("--plan"),
    hasFlag("--shard-files"),
    hasFlag("--verify-junit"),
  ].filter(Boolean).length;

  if (modes !== 1) {
    console.error("ci-gate: specify exactly one mode (--self-check | --plan | --shard-files | --verify-junit)");
    printUsage(process.stderr);
    process.exit(2);
  }

  try {
    if (hasFlag("--self-check")) {
      const cfg = loadCiGateConfig(repoRoot, configRel, { required: false });
      if (!cfg) {
        console.log(`ci-gate: no ci_gate section in ${configRel} (skipping)`);
        process.exit(0);
      }
      console.log(
        `ci-gate: schema ok (shards=${cfg.sharding.shards}, routes=${Object.keys(cfg.routes).length}, full_floor=${cfg.junit_gate.full_floor}, docs_floor=${cfg.junit_gate.docs_floor})`,
      );
      process.exit(0);
    }

    if (hasFlag("--plan")) {
      const cfg = loadCiGateConfig(repoRoot, configRel, { required: true });
      const pathsArg = hasFlag("--paths") ? (getFlag("--paths") ?? "") : undefined;
      const plan = planCi({
        repoRoot,
        config: cfg,
        base: getFlag("--base") ?? process.env.PR_BASE ?? "",
        head: getFlag("--head") ?? process.env.PR_HEAD ?? "",
        pathsArg,
      });
      if (plan.warning) {
        console.error(`::warning::${plan.warning}`);
      }
      const ghOut = getFlag("--github-output");
      if (ghOut) {
        const outMap = {
          tier: plan.tier,
          floor: String(plan.floor),
          max_skipped: String(plan.max_skipped),
          shards_json: JSON.stringify(plan.shards),
          total_shards: String(plan.total_shards),
          routes_json: JSON.stringify(plan.routes),
        };
        for (const [k, v] of Object.entries(plan.routes)) {
          outMap[`route_${k}`] = v ? "true" : "false";
        }
        writeGithubOutputs(ghOut, outMap);
      }
      if (hasFlag("--json")) {
        console.log(JSON.stringify(plan, null, 2));
      } else {
        console.log(
          `ci-gate: plan tier=${plan.tier} reason=${plan.reason} shards=${JSON.stringify(plan.shards)} floor=${plan.floor} routes=${JSON.stringify(plan.routes)} changed=${plan.changed.length}`,
        );
      }
      process.exit(0);
    }

    if (hasFlag("--shard-files")) {
      const cfg = loadCiGateConfig(repoRoot, configRel, { required: true });
      const shardSpec = getFlag("--shard") ?? "";
      const match = /^(\d+)\/(\d+)$/.exec(shardSpec);
      if (!match) {
        console.error(`ci-gate: --shard must be <index>/<total> (got ${JSON.stringify(shardSpec)})`);
        process.exit(2);
      }
      const shardIndex = Number.parseInt(match[1], 10);
      const totalShards = Number.parseInt(match[2], 10);
      const tier = getFlag("--tier") ?? "full";
      const result = partitionShards({ repoRoot, config: cfg, shardIndex, totalShards, tier });
      if (result.warning) {
        console.error(`::warning::${result.warning}`);
      }
      const outputFile = getFlag("--output-file");
      if (outputFile) {
        mkdirSync(dirname(resolve(outputFile)), { recursive: true });
        writeFileSync(resolve(outputFile), `${result.files.join("\n")}${result.files.length ? "\n" : ""}`, "utf8");
      }
      const ghOut = getFlag("--github-output");
      if (ghOut) {
        const entries = { count: String(result.files.length) };
        if (outputFile) entries.file_list_path = resolve(outputFile);
        writeGithubOutputs(ghOut, entries);
      }
      if (hasFlag("--json")) {
        console.log(JSON.stringify(result, null, 2));
      } else if (!outputFile) {
        process.stdout.write(`${result.files.join("\n")}${result.files.length ? "\n" : ""}`);
      } else {
        console.log(
          `ci-gate: shard ${shardIndex}/${totalShards} selected ${result.files.length}/${result.totalFiles} files (load=${result.load}, all_loads=${JSON.stringify(result.bucketLoads)})`,
        );
      }
      process.exit(0);
    }

    if (hasFlag("--verify-junit")) {
      const cfg = loadCiGateConfig(repoRoot, configRel, { required: false });
      const tier = getFlag("--tier") ?? "full";
      const floorFlag = getFlag("--floor");
      const maxSkipFlag = getFlag("--max-skipped");
      const parseNonNegativeIntOverride = (raw, flagName) => {
        const trimmed = String(raw).trim();
        if (!/^\d+$/.test(trimmed)) {
          throw new Error(`${flagName} must be a non-negative integer (got ${JSON.stringify(raw)})`);
        }
        const value = Number(trimmed);
        if (!Number.isSafeInteger(value)) {
          throw new Error(`${flagName} exceeds safe integer range (got ${JSON.stringify(raw)})`);
        }
        return value;
      };
      const floor =
        floorFlag !== undefined && floorFlag !== ""
          ? parseNonNegativeIntOverride(floorFlag, "--floor")
          : cfg
            ? tier === "docs"
              ? cfg.junit_gate.docs_floor
              : cfg.junit_gate.full_floor
            : 0;
      const maxSkipped =
        maxSkipFlag !== undefined && maxSkipFlag !== ""
          ? parseNonNegativeIntOverride(maxSkipFlag, "--max-skipped")
          : cfg
            ? cfg.junit_gate.max_skipped
            : 10;
      const expectedReportsFlag = getFlag("--expected-reports");
      const expectedReports =
        expectedReportsFlag !== undefined && expectedReportsFlag !== ""
          ? parseNonNegativeIntOverride(expectedReportsFlag, "--expected-reports")
          : 1;
      const upstreamFlag = getFlag("--upstream-ok");
      const upstreamOk = upstreamFlag === undefined ? true : upstreamFlag.toLowerCase() === "true";

      const flagsWithValues = new Set([
        "--repo",
        "--config",
        "--tier",
        "--floor",
        "--max-skipped",
        "--expected-reports",
        "--upstream-ok",
        "--summary-path",
      ]);
      const positional = [];
      for (let i = 0; i < argv.length; i += 1) {
        const tok = argv[i];
        if (flagsWithValues.has(tok)) {
          i += 1;
          continue;
        }
        if (tok.startsWith("--")) continue;
        positional.push(tok);
      }

      const summaryPath = getFlag("--summary-path") ?? process.env.GITHUB_STEP_SUMMARY ?? "";
      const verdict = verifyJunitReports({
        paths: positional,
        tier,
        floor,
        maxSkipped,
        expectedReports,
        upstreamOk,
        summaryPath,
      });

      if (!verdict.ok) {
        console.error(`ci-gate: verification failed (${verdict.summaryLine}):`);
        for (const reason of verdict.reasons) {
          console.error(`  - ${reason}`);
        }
        process.exit(1);
      }
      console.log(`ci-gate: verification passed (${verdict.summaryLine})`);
      process.exit(0);
    }
  } catch (err) {
    console.error(`ci-gate: ${err.message}`);
    process.exit(1);
  }
}

let isMain = false;
if (process.argv[1]) {
  try {
    isMain = realpathSync(process.argv[1]) === realpathSync(fileURLToPath(import.meta.url));
  } catch {
    isMain = resolve(process.argv[1]) === resolve(fileURLToPath(import.meta.url));
  }
}
if (isMain) {
  runCli(process.argv.slice(2));
}
