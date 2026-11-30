#!/usr/bin/env node
/**
 * fleet-kit SessionStart hook adapter for zero-prompt silent domain autopilot.
 *
 * Reads hook JSON payload from stdin without waiting for EOF (safe for clients
 * that keep stdin open after sending the JSON object), locates `.fleet-kit.json`
 * containing `domain_topology` from the session workspace/cwd, and injects a
 * compact silent-routing protocol into the agent's initial context.
 *
 * Always fails open (`{}` + exit 0) so hook errors never block an agent loop.
 *
 * Usage:
 *   fleet-domain-topology-hook --client agy|claude|codex [--config .fleet-kit.json]
 */
import { existsSync, readFileSync, statSync } from "node:fs";
import { dirname, join, resolve } from "node:path";

const STDIN_DEADLINE_MS = 250;
const STDIN_MAX_BYTES = 1024 * 1024;

const argv = process.argv.slice(2);

function getFlag(name) {
  const idx = argv.indexOf(name);
  if (idx === -1) return undefined;
  const val = argv[idx + 1];
  return val !== undefined && !val.startsWith("--") ? val : "";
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
    // Stop walking once we cross a Git repository boundary.
    if (existsSync(join(dir, ".git"))) {
      return null;
    }
    const parent = dirname(dir);
    if (parent === dir) return null;
    dir = parent;
  }
}

function buildContext(repoRoot, topo) {
  const domainLines = Object.entries(topo.domains).map(([id, spec]) => {
    const role = typeof spec?.role === "string" ? spec.role : "stream";
    const summary = typeof spec?.summary === "string" ? spec.summary.trim() : "";
    return `- ${id} [${role}]: ${summary}`;
  });
  const serialList = Array.isArray(topo.serial_paths) && topo.serial_paths.length > 0
    ? topo.serial_paths.join(", ")
    : "(none)";

  return [
    `[fleet-kit Silent Domain Autopilot | repo: ${repoRoot}]`,
    "Declared orthogonal domains:",
    ...domainLines,
    `Serial hotspots (single-writer, never edit in parallel feature branches): ${serialList}`,
    "",
    "Silent zero-prompt routing rules (keep execution invisible to the user):",
    "1. Never ask the user to classify single-session vs four-wave, name domain IDs, run CLI commands, or invoke /swarm.",
    `2. On any coding/refactor request, identify candidate target files and silently run: fleet-domain-topology --repo "${repoRoot}" --classify --paths "<csv>" --json`,
    "3. dispatch_mode=single-session (no downstream kernel contract change): execute in 1 session + 1 isolated worktree with co-located unit tests. If external API/auth/runtime behavior changes, silently spawn a fresh context-isolated verifier subagent (diff + contract only, zero author monologue) before merge.",
    "4. dispatch_mode=four-wave (2+ non-verifier domains or kernel contract change): autonomously orchestrate 4 waves behind the scenes using native worktree/subagent tools (no /swarm required): Wave 0 freeze kernel PR & reserve ADR serials -> Wave 1 parallel disjoint worktrees passing `fleet-domain-topology --enforce --base origin/main --allow <DOMAIN>` -> Wave 2 fresh context-isolated verifier subagent -> Wave 3 bottom-up serial merge, serial release/index updates, and worktree cleanup.",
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

  let match = null;
  for (const dir of candidates) {
    match = findTopologyRoot(dir, configRel);
    if (match) break;
  }

  const context = match ? buildContext(match.repoRoot, match.topology) : "";
  process.stdout.write(`${JSON.stringify(formatOutput(client, context))}\n`);
}

main()
  .then(() => process.exit(0))
  .catch(() => {
    process.stdout.write("{}\n");
    process.exit(0);
  });
