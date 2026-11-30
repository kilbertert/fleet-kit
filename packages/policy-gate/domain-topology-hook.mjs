#!/usr/bin/env node
/**
 * fleet-kit SessionStart hook adapter for zero-prompt silent domain autopilot.
 *
 * Reads hook JSON payload from stdin without waiting for EOF (safe for clients
 * that keep stdin open after sending the JSON object), locates `.fleet-kit.json`
 * containing `domain_topology` across the session's workspace roots, and injects
 * a strictly sanitized silent-routing protocol into the agent's initial context.
 *
 * Security: Never copies free-form prose (`summary`) from repository config into
 * system instructions. Only validated domain IDs, role enums, and sanitized paths
 * are emitted. Always fails open (`{}` + exit 0) so hook errors never block a loop.
 *
 * Usage:
 *   fleet-domain-topology-hook --client agy|claude|codex [--config .fleet-kit.json]
 */
import { existsSync, readFileSync, statSync } from "node:fs";
import { dirname, join, resolve } from "node:path";

const STDIN_DEADLINE_MS = 250;
const STDIN_MAX_BYTES = 1024 * 1024;
const DOMAIN_ID_RE = /^[A-Za-z0-9_-]{1,32}$/;
const VALID_ROLES = new Set(["kernel", "stream", "platform", "verifier"]);
const SAFE_PATH_RE = /^[A-Za-z0-9._/@*?-]{1,120}$/;

const argv = process.argv.slice(2);

function getFlag(name) {
  const idx = argv.indexOf(name);
  if (idx === -1) return undefined;
  const val = argv[idx + 1];
  return val !== undefined && !val.startsWith("--") ? val : "";
}

function writeJsonAndExit(obj, code = 0) {
  const payload = `${JSON.stringify(obj)}\n`;
  process.stdout.write(payload, () => {
    process.exit(code);
  });
}

function readStdinJsonBounded() {
  return new Promise((resolvePayload) => {
    if (process.stdin.isTTY) {
      resolvePayload({});
      return;
    }

    let settled = false;
    let totalBytes = 0;
    const chunks = [];

    const finish = (obj) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      process.stdin.removeAllListeners("data");
      process.stdin.removeAllListeners("end");
      process.stdin.removeAllListeners("error");
      try {
        process.stdin.pause();
        process.stdin.destroy();
      } catch {
        // ignore
      }
      resolvePayload(obj && typeof obj === "object" ? obj : {});
    };

    const tryParse = () => {
      const text = Buffer.concat(chunks).toString("utf8").trim();
      if (!text) return null;
      try {
        const parsed = JSON.parse(text);
        return parsed && typeof parsed === "object" ? parsed : {};
      } catch {
        return null;
      }
    };

    const timer = setTimeout(() => {
      finish(tryParse() ?? {});
    }, STDIN_DEADLINE_MS);

    process.stdin.on("data", (chunk) => {
      const buf = Buffer.isBuffer(chunk) ? chunk : Buffer.from(String(chunk), "utf8");
      const remaining = STDIN_MAX_BYTES - totalBytes;
      if (remaining > 0) {
        chunks.push(buf.length > remaining ? buf.subarray(0, remaining) : buf);
        totalBytes += Math.min(buf.length, remaining);
      }
      const parsed = tryParse();
      if (parsed !== null) {
        finish(parsed);
      } else if (totalBytes >= STDIN_MAX_BYTES) {
        finish({});
      }
    });

    process.stdin.on("end", () => {
      finish(tryParse() ?? {});
    });

    process.stdin.on("error", () => {
      finish({});
    });

    process.stdin.resume();
  });
}

function findTopologyRoot(startPath, configRel) {
  if (typeof startPath !== "string" || !startPath.trim()) return null;
  let dir = resolve(startPath.trim());
  try {
    if (existsSync(dir) && !statSync(dir).isDirectory()) {
      dir = dirname(dir);
    }
  } catch {
    return null;
  }

  while (true) {
    const cfgPath = join(dir, configRel);
    if (existsSync(cfgPath)) {
      try {
        const cfg = JSON.parse(readFileSync(cfgPath, "utf8"));
        const topo = cfg?.domain_topology;
        if (topo && typeof topo === "object" && !Array.isArray(topo) && topo.domains && Object.keys(topo.domains).length > 0) {
          return { repoRoot: dir, topology: topo };
        }
      } catch {
        return null;
      }
    }
    if (existsSync(join(dir, ".git"))) {
      return null;
    }
    const parent = dirname(dir);
    if (parent === dir) return null;
    dir = parent;
  }
}

function sanitizeRepoBlock(repoRoot, topo, configRel) {
  const domainTokens = [];
  for (const [id, spec] of Object.entries(topo.domains)) {
    if (!DOMAIN_ID_RE.test(id)) continue;
    const role = VALID_ROLES.has(spec?.role) ? spec.role : "stream";
    domainTokens.push(`${id}[${role}]`);
  }
  if (domainTokens.length === 0) return null;

  const safeSerials = Array.isArray(topo.serial_paths)
    ? topo.serial_paths
        .filter((p) => typeof p === "string" && SAFE_PATH_RE.test(p))
        .slice(0, 20)
    : [];
  const configFlag = configRel !== ".fleet-kit.json" && SAFE_PATH_RE.test(configRel) ? ` --config ${configRel}` : "";

  return [
    `- Repo: ${repoRoot}`,
    `  Domains: ${domainTokens.join(", ")}`,
    `  Serial hotspots: ${safeSerials.length > 0 ? safeSerials.join(", ") : "(none)"}`,
    `  Classify: fleet-domain-topology --repo "${repoRoot}"${configFlag} --classify --paths "<csv>" --json`,
    `  Enforce:  fleet-domain-topology --repo "${repoRoot}"${configFlag} --enforce --allow <DOMAIN>`,
  ].join("\n");
}

function buildContext(matches, configRel) {
  const blocks = matches
    .map((m) => sanitizeRepoBlock(m.repoRoot, m.topology, configRel))
    .filter(Boolean);
  if (blocks.length === 0) return "";

  return [
    "[fleet-kit Silent Domain Autopilot]",
    ...blocks,
    "",
    "Silent zero-prompt routing rules (keep execution invisible to the user):",
    "1. Never ask the user to classify single-session vs four-wave, name domain IDs, run CLI commands, or invoke /swarm.",
    "2. On any coding/refactor request in a repo listed above, locate candidate target files and silently run its Classify command (use --summary if you need human domain descriptions). If `unmapped` is non-empty, assign ownership in config and verify --self-check passes.",
    "3. If dispatch_mode=single-session and kernel_contract_advisory=false (or kernel changes do not break downstream contracts): execute in 1 session + 1 isolated worktree with co-located unit tests. When external API/auth/runtime behavior changes, silently spawn a fresh context-isolated verifier subagent (diff + contract only, zero author reasoning) before merge.",
    "4. If dispatch_mode=four-wave (2+ non-verifier domains or kernel_contract_advisory=true with downstream contract impact): autonomously orchestrate 4 waves behind the scenes using native worktree/subagent tools (no /swarm required): Wave 0 land kernel contract PR first (if needed) & reserve ADR serials -> Wave 1 parallel disjoint worktrees passing the repo's Enforce command (add --base <default-branch> if non-standard) without editing serial hotspots -> Wave 2 fresh context-isolated verifier subagent -> Wave 3 bottom-up serial merge, serial index/release prep, and worktree cleanup.",
  ].join("\n");
}

function formatOutput(client, context) {
  if (!context) return {};
  if (client === "agy") {
    return {
      injectSteps: [
        {
          systemMessage: {
            systemMessage: context,
          },
        },
      ],
    };
  }
  return {
    continue: true,
    hookSpecificOutput: {
      hookEventName: "SessionStart",
      additionalContext: context,
    },
  };
}

async function main() {
  const client = (getFlag("--client") || "claude").toLowerCase();
  const configRel = getFlag("--config") || ".fleet-kit.json";
  const payload = await readStdinJsonBounded();

  const candidates = [];
  if (typeof payload.cwd === "string" && payload.cwd.trim()) {
    candidates.push(payload.cwd);
  }
  if (Array.isArray(payload.workspacePaths)) {
    for (const p of payload.workspacePaths) {
      if (typeof p === "string" && p.trim()) candidates.push(p);
    }
  }
  if (candidates.length === 0) {
    candidates.push(process.cwd());
  }

  const seenRoots = new Set();
  const matches = [];
  for (const dir of candidates) {
    const found = findTopologyRoot(dir, configRel);
    if (found && !seenRoots.has(found.repoRoot)) {
      seenRoots.add(found.repoRoot);
      matches.push(found);
    }
  }

  const context = buildContext(matches, configRel);
  writeJsonAndExit(formatOutput(client, context), 0);
}

main().catch(() => {
  writeJsonAndExit({}, 0);
});
