#!/usr/bin/env node
/**
 * Zero-dependency, zero-copy MCP subsetting proxy for WebSearchCrawl v4.0.
 *   - Raw Buffer passthrough on normal tool calls
 *   - Profile tool filtering (--profile core|full) matched to v4 MCP tools
 *   - Lazy respawn after --idle-ms child reap (never kills the host stdio bridge)
 */

import { spawn } from "node:child_process";

const PROFILES = {
  core: new Set([
    "crawl_fetch",
    "crawl_site",
    "crawl_search",
    "crawl_doc",
    "crawl_memory_search",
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
  return { profile: PROFILES[profile] !== undefined ? profile : "core", idleMs, childCmd };
}

const { profile, idleMs, childCmd } = parseArgs(process.argv.slice(2));
if (childCmd.length === 0) {
  process.stderr.write("Usage: node wsc/mcp_proxy.mjs [--profile core|full] [--idle-ms N] -- <cmd> [args...]\n");
  process.exit(2);
}

const allowSet = PROFILES[profile];
const pendingToolListIds = new Set();
let child = null;
let intentionalReap = false;
let stdinEnded = false;
let idleTimer = null;
let lastActivity = Date.now();
let outBuf = Buffer.alloc(0);

function ensureChild() {
  if (child && !child.killed && child.exitCode === null) return child;
  intentionalReap = false;
  outBuf = Buffer.alloc(0);
  const c = spawn(childCmd[0], childCmd.slice(1), {
    stdio: ["pipe", "pipe", "inherit"],
    windowsHide: true,
  });
  c.stdout.on("data", (chunk) => {
    bumpIdle();
    outBuf = Buffer.concat([outBuf, chunk]);
    let nl;
    while ((nl = outBuf.indexOf(10)) !== -1) {
      const line = outBuf.subarray(0, nl + 1);
      outBuf = outBuf.subarray(nl + 1);
      if (allowSet && pendingToolListIds.size > 0) {
        try {
          const msg = JSON.parse(line.toString("utf8"));
          if (msg && pendingToolListIds.has(msg.id) && msg.result && Array.isArray(msg.result.tools)) {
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
    if (child === c) child = null;
    if (intentionalReap && !stdinEnded) return;
    process.exit(code ?? 0);
  });
  child = c;
  return c;
}

function bumpIdle() {
  lastActivity = Date.now();
  if (idleMs > 0) {
    clearTimeout(idleTimer);
    idleTimer = setTimeout(() => {
      if (child && Date.now() - lastActivity >= idleMs * 0.9) {
        intentionalReap = true;
        child.kill();
      }
    }, idleMs);
    idleTimer.unref();
  }
}

let inBuf = Buffer.alloc(0);
process.stdin.on("data", (chunk) => {
  bumpIdle();
  const c = ensureChild();
  inBuf = Buffer.concat([inBuf, chunk]);
  let nl;
  while ((nl = inBuf.indexOf(10)) !== -1) {
    const line = inBuf.subarray(0, nl + 1);
    inBuf = inBuf.subarray(nl + 1);
    if (allowSet && line.includes("tools/list")) {
      try {
        const msg = JSON.parse(line.toString("utf8"));
        if (msg && msg.method === "tools/list" && msg.id !== undefined) pendingToolListIds.add(msg.id);
      } catch {}
    }
    c.stdin.write(line);
  }
});
process.stdin.on("end", () => {
  stdinEnded = true;
  if (child) child.stdin.end();
  else process.exit(0);
});
process.on("SIGINT", () => { if (child) child.kill("SIGINT"); process.exit(0); });
process.on("SIGTERM", () => { if (child) child.kill("SIGTERM"); process.exit(0); });
