#!/usr/bin/env node
/**
 * Zero-dependency MCP subsetting + idle-reap proxy for WebSearchCrawl v4.2.
 *   - Fixes P0-4: caches `initialize` + `notifications/initialized` and replays handshake on lazy respawn
 *   - Fixes race crash: uses WeakSet (`reapedChildren`) instead of a single mutable boolean
 *   - Windows process-tree kill (`taskkill /F /T /PID`) prevents zombie Chromium/llama-server leaks
 */

import { spawn, spawnSync } from "node:child_process";

const PROFILES = {
  core: new Set([
    "crawl_fetch",
    "crawl_site",
    "crawl_search",
    "crawl_doc",
    "crawl_memory_search",
    "crawl_doctor",
  ]),
  standard: new Set([
    "crawl_fetch",
    "crawl_site",
    "crawl_map",
    "crawl_batch",
    "crawl_search",
    "crawl_doc",
    "crawl_memory_search",
    "crawl_watch",
    "crawl_doctor",
  ]),
  full: null,
};

function parseArgs(argv) {
  let profile = (process.env.WSC_MCP_PROFILE || "core").trim().toLowerCase();
  let idleMs = Number(process.env.WSC_MCP_PROXY_IDLE_MS || 0);
  const sep = argv.indexOf("--");
  const own = sep === -1 ? argv : argv.slice(0, sep);
  const childCmd = sep === -1 ? [] : argv.slice(sep + 1);
  for (let i = 0; i < own.length; i++) {
    if (own[i] === "--profile" && own[i + 1]) {
      profile = own[++i].trim().toLowerCase();
    } else if (own[i] === "--idle-ms" && own[i + 1]) {
      idleMs = Number(own[++i]) || 0;
    }
  }
  if (!Object.prototype.hasOwnProperty.call(PROFILES, profile)) {
    process.stderr.write(`Unknown --profile "${profile}". Allowed: ${Object.keys(PROFILES).join("|")}\n`);
    process.exit(2);
  }
  return { profile, idleMs, childCmd };
}

const { profile, idleMs, childCmd } = parseArgs(process.argv.slice(2));
if (childCmd.length === 0) {
  process.stderr.write("Usage: node wsc/surfaces/mcp_proxy.mjs [--profile core|standard|full] [--idle-ms N] -- <cmd> [args...]\n");
  process.exit(2);
}

const allowSet = PROFILES[profile];
const pendingToolListIds = new Set();
const inFlightIds = new Set();
const probeIds = new Set();
const reapedChildren = new WeakSet();

let child = null;
let stdinEnded = false;
let idleTimer = null;
let lastActivity = Date.now();

// Handshake replay state for safe idle respawn
let cachedInitLine = null;
let cachedInitializedLine = null;
let replayInitId = null;
let waitingReplayInit = false;
let queuedLines = [];

function killTree(proc) {
  if (!proc || proc.exitCode !== null) return;
  if (process.platform === "win32" && proc.pid) {
    try {
      spawnSync("taskkill", ["/F", "/T", "/PID", String(proc.pid)], { stdio: "ignore", windowsHide: true, timeout: 4000 });
    } catch {}
  }
  try { proc.kill(); } catch {}
}

function flushQueue() {
  if (!child || child.exitCode !== null || waitingReplayInit) return;
  while (queuedLines.length > 0) {
    const line = queuedLines.shift();
    if (!child.stdin.destroyed && !child.stdin.writableEnded) {
      child.stdin.write(line);
    }
  }
  if (stdinEnded && !child.stdin.destroyed && !child.stdin.writableEnded) {
    child.stdin.end();
  }
}

function failQueuedRequests(reason) {
  while (queuedLines.length > 0) {
    const raw = queuedLines.shift();
    try {
      const req = JSON.parse(raw.toString("utf8"));
      if (req && req.id !== undefined) {
        inFlightIds.delete(req.id);
        probeIds.delete(req.id);
        pendingToolListIds.delete(req.id);
        process.stdout.write(
          JSON.stringify({
            jsonrpc: "2.0",
            id: req.id,
            error: { code: -32002, message: reason },
          }) + "\n",
        );
      }
    } catch {}
  }
}

function ensureChild(replayHandshake = false) {
  if (child && !child.killed && child.exitCode === null) return child;
  let outBuf = Buffer.alloc(0);
  const c = spawn(childCmd[0], childCmd.slice(1), {
    stdio: ["pipe", "pipe", "inherit"],
    windowsHide: true,
    env: { ...process.env, WSC_MCP_SUPERVISED: "1" },
  });
  c.stdout.on("data", (chunk) => {
    if (reapedChildren.has(c)) return;
    outBuf = Buffer.concat([outBuf, chunk]);
    let nl;
    while ((nl = outBuf.indexOf(10)) !== -1) {
      const line = outBuf.subarray(0, nl + 1);
      outBuf = outBuf.subarray(nl + 1);
      const needsInspect = waitingReplayInit || inFlightIds.size > 0 || (allowSet && pendingToolListIds.size > 0);
      if (needsInspect) {
        try {
          const msg = JSON.parse(line.toString("utf8"));
          if (waitingReplayInit && msg && msg.id === replayInitId) {
            waitingReplayInit = false;
            replayInitId = null;
            if (msg.error || !msg.result) {
              const errMsg = String(msg.error?.message || "MCP replay initialize failed");
              failQueuedRequests(errMsg);
              const bad = child;
              if (bad === c) {
                reapedChildren.add(bad);
                child = null;
                killTree(bad);
              }
              if (stdinEnded) process.exit(1);
              continue;
            }
            if (cachedInitializedLine && !c.stdin.destroyed && !c.stdin.writableEnded) {
              c.stdin.write(cachedInitializedLine);
            }
            flushQueue();
            continue;
          }
          const isResponse = Boolean(
            msg &&
              msg.id !== undefined &&
              msg.method === undefined &&
              (Object.prototype.hasOwnProperty.call(msg, "result") || Object.prototype.hasOwnProperty.call(msg, "error")),
          );
          if (isResponse) {
            inFlightIds.delete(msg.id);
            if (!probeIds.delete(msg.id)) bumpIdle();
          }
          if (allowSet && isResponse && pendingToolListIds.has(msg.id) && msg.result && Array.isArray(msg.result.tools)) {
            pendingToolListIds.delete(msg.id);
            msg.result.tools = msg.result.tools.filter((t) => allowSet.has(t.name));
            process.stdout.write(JSON.stringify(msg) + "\n");
            continue;
          }
        } catch {}
      }
      process.stdout.write(line);
    }
  });
  c.on("exit", (code) => {
    if (child === c) {
      child = null;
      inFlightIds.clear();
      probeIds.clear();
      if (waitingReplayInit) {
        waitingReplayInit = false;
        replayInitId = null;
        failQueuedRequests("MCP child exited during replay initialize");
      }
    }
    if (reapedChildren.has(c)) return;
    process.exit(code ?? 0);
  });
  child = c;

  if (replayHandshake && cachedInitLine) {
    try {
      const initObj = JSON.parse(cachedInitLine.toString("utf8"));
      replayInitId = "__wsc_replay_init_" + Date.now();
      initObj.id = replayInitId;
      waitingReplayInit = true;
      c.stdin.write(JSON.stringify(initObj) + "\n");
    } catch {
      waitingReplayInit = false;
      replayInitId = null;
    }
  }
  return c;
}

function bumpIdle() {
  lastActivity = Date.now();
  if (idleMs > 0) {
    clearTimeout(idleTimer);
    idleTimer = setTimeout(() => {
      if (child && !waitingReplayInit && inFlightIds.size === 0 && Date.now() - lastActivity >= idleMs * 0.9) {
        const victim = child;
        reapedChildren.add(victim);
        child = null;
        // EOF lets a finished stdio worker release its own resources.
        // Do not terminate other processes launched by a completed tool.
        victim.stdin.end();
        setTimeout(() => {
          if (victim.exitCode === null && !victim.killed) victim.kill();
        }, 5000).unref();
      } else if (child && inFlightIds.size > 0) {
        bumpIdle();
      }
    }, idleMs);
    idleTimer.unref();
  }
}

let inBuf = Buffer.alloc(0);
process.stdin.on("data", (chunk) => {
  inBuf = Buffer.concat([inBuf, chunk]);
  let nl;
  while ((nl = inBuf.indexOf(10)) !== -1) {
    const line = inBuf.subarray(0, nl + 1);
    inBuf = inBuf.subarray(nl + 1);
    let parsed = null;
    try {
      parsed = JSON.parse(line.toString("utf8"));
    } catch {}
    if (allowSet && parsed && parsed.method === "tools/call") {
      const toolName = String(parsed.params?.name || "");
      if (!allowSet.has(toolName)) {
        if (parsed.id !== undefined) {
          process.stdout.write(
            JSON.stringify({
              jsonrpc: "2.0",
              id: parsed.id,
              error: {
                code: -32601,
                message: `Tool "${toolName}" is not permitted under MCP profile "${profile}"`,
              },
            }) + "\n",
          );
        }
        continue;
      }
    }
    const isInit = Boolean(parsed && parsed.method === "initialize");
    const needSpawn = !child || child.killed || child.exitCode !== null;
    // tbxark/mcp-proxy probes via ping or tools/list. Forward and track
    // these requests normally but don't let them pin a worker indefinitely.
    const probe = parsed?.method === "ping" || parsed?.method === "tools/list";
    if (probe && parsed.id !== undefined) probeIds.add(parsed.id);
    if (!probe || needSpawn) bumpIdle();
    const shouldReplay = needSpawn && !isInit && Boolean(cachedInitLine);
    if (isInit) {
      cachedInitLine = Buffer.from(line);
    } else if (parsed && parsed.method === "notifications/initialized") {
      cachedInitializedLine = Buffer.from(line);
    } else if (allowSet && parsed && parsed.method === "tools/list" && parsed.id !== undefined) {
      pendingToolListIds.add(parsed.id);
    }
    if (parsed && parsed.id !== undefined && parsed.method) {
      inFlightIds.add(parsed.id);
    }
    const c = ensureChild(shouldReplay);
    if (waitingReplayInit) {
      queuedLines.push(Buffer.from(line));
    } else {
      c.stdin.write(line);
    }
  }
});
process.stdin.on("end", () => {
  stdinEnded = true;
  if (!child) {
    process.exit(0);
  } else if (!waitingReplayInit && queuedLines.length === 0) {
    if (!child.stdin.destroyed && !child.stdin.writableEnded) {
      child.stdin.end();
    }
  }
});
process.on("SIGINT", () => { killTree(child); process.exit(0); });
process.on("SIGTERM", () => { killTree(child); process.exit(0); });
