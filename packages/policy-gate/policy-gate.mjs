#!/usr/bin/env node
/**
 * fleet-kit deterministic policy gate runner.
 *
 * Reads optional `.fleet-kit.json` from the target repository root:
 *   {
 *     "schema": "fleet.config/v1",
 *     "fleet_kit_ref": "v1",
 *     "consensus_compatibility": ">=1.0.0 <2.0.0",
 *     "policy_gate": {
 *       "adr_check": true,
 *       "custom_checks": [
 *         "node tools/verification/conflict-surface.mjs --self-check"
 *       ]
 *     }
 *   }
 *
 * Runs:
 *   1. `.fleet-kit.json` contract validation (if present);
 *   2. ADR structure & coverage check (`adr-check.mjs`) when enabled;
 *   3. Project-declared `custom_checks` in order (fail-closed).
 */
import { execFileSync, spawnSync } from "node:child_process";
import { existsSync, readFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = dirname(fileURLToPath(import.meta.url));
const argv = process.argv.slice(2);

function getFlag(name) {
  const idx = argv.indexOf(name);
  if (idx === -1) return undefined;
  const val = argv[idx + 1];
  return val && !val.startsWith("--") ? val : "";
}

const repoRoot = resolve(getFlag("--repo") ?? process.env.FLEET_REPO_ROOT ?? process.cwd());
const baseRef = getFlag("--base") ?? process.env.FLEET_ADR_BASE ?? process.env.AFK_ADR_BASE ?? "";
const runAll = argv.includes("--all");
const configRel = getFlag("--config") ?? ".fleet-kit.json";
const configPath = join(repoRoot, configRel);

let config = {};
if (existsSync(configPath)) {
  try {
    config = JSON.parse(readFileSync(configPath, "utf8"));
  } catch (err) {
    console.error(`policy-gate: failed to parse ${configRel}: ${err.message}`);
    process.exit(1);
  }
  if (config.schema !== "fleet.config/v1") {
    console.error(`policy-gate: ${configRel} must declare "schema": "fleet.config/v1" (got ${JSON.stringify(config.schema)})`);
    process.exit(1);
  }
  if (typeof config.fleet_kit_ref !== "string" || !config.fleet_kit_ref.trim()) {
    console.error(`policy-gate: ${configRel} must declare non-empty "fleet_kit_ref"`);
    process.exit(1);
  }
  if (typeof config.consensus_compatibility !== "string" || !config.consensus_compatibility.trim()) {
    console.error(`policy-gate: ${configRel} must declare non-empty "consensus_compatibility"`);
    process.exit(1);
  }
  console.log(`policy-gate: config ok (${configRel}, ref=${config.fleet_kit_ref}, consensus=${config.consensus_compatibility})`);
}

const gateCfg = config.policy_gate && typeof config.policy_gate === "object" ? config.policy_gate : {};
const adrEnabled = gateCfg.adr_check !== undefined ? Boolean(gateCfg.adr_check) : existsSync(join(repoRoot, "docs", "adr"));

if (adrEnabled) {
  const adrScript = join(__dirname, "adr-check.mjs");
  const args = [adrScript];
  if (runAll) {
    args.push("--all");
  } else if (baseRef) {
    args.push("--base", baseRef);
  } else {
    console.error("policy-gate: ADR check is enabled but neither --base nor --all was provided");
    process.exit(1);
  }
  const res = spawnSync(process.execPath, args, {
    cwd: repoRoot,
    env: { ...process.env, AFK_ADR_ROOT: repoRoot },
    stdio: "inherit",
  });
  if (res.status !== 0) {
    process.exit(res.status ?? 1);
  }
}

if (config.domain_topology !== undefined) {
  if (!config.domain_topology || typeof config.domain_topology !== "object" || Array.isArray(config.domain_topology)) {
    console.error(`policy-gate: ${configRel} "domain_topology" must be an object`);
    process.exit(1);
  }
  const topologyScript = join(__dirname, "domain-topology.mjs");
  const selfCheckRes = spawnSync(
    process.execPath,
    [topologyScript, "--repo", repoRoot, "--config", configRel, "--self-check"],
    { cwd: repoRoot, env: process.env, stdio: "inherit" },
  );
  if (selfCheckRes.status !== 0) {
    process.exit(selfCheckRes.status ?? 1);
  }
  if (baseRef) {
    const classifyRes = spawnSync(
      process.execPath,
      [topologyScript, "--repo", repoRoot, "--config", configRel, "--classify", "--base", baseRef, "--committed-only"],
      { cwd: repoRoot, env: process.env, stdio: "inherit" },
    );
    if (classifyRes.status !== 0) {
      console.warn("policy-gate: topology classification unavailable (e.g. shallow checkout); continuing with policy checks");
    }
  }
}

if (config.ci_gate !== undefined) {
  const ciGateScript = join(__dirname, "ci-gate.mjs");
  const ciGateRes = spawnSync(
    process.execPath,
    [ciGateScript, "--repo", repoRoot, "--config", configRel, "--self-check"],
    { cwd: repoRoot, env: process.env, stdio: "inherit" },
  );
  if (ciGateRes.status !== 0) {
    process.exit(ciGateRes.status ?? 1);
  }
}

const customChecks = Array.isArray(gateCfg.custom_checks) ? gateCfg.custom_checks : [];
for (const cmd of customChecks) {
  if (typeof cmd !== "string" || !cmd.trim()) {
    console.error(`policy-gate: invalid custom_checks entry: ${JSON.stringify(cmd)}`);
    process.exit(1);
  }
  console.log(`policy-gate: running custom check: ${cmd}`);
  const res = spawnSync("bash", ["-euo", "pipefail", "-c", cmd], {
    cwd: repoRoot,
    env: process.env,
    stdio: "inherit",
  });
  if (res.status !== 0) {
    console.error(`policy-gate: custom check failed (${res.status}): ${cmd}`);
    process.exit(res.status ?? 1);
  }
}

console.log("policy-gate: all checks passed");
