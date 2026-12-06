#!/usr/bin/env node
/**
 * Zero-dependency, zero-copy MCP subsetting proxy for web-search-crawl.
 * Modeled directly on D:\Apps\CuaDriver\mcp-proxy.mjs:
 *   - Raw Buffer passthrough (zero JSON re-serialization on normal tool calls)
 *   - Profile tool filtering (--profile core|full) so agents pay minimal context tokens
 *   - Optional idle child reap (--idle-ms) to avoid 1GB+ resident Python memory bloat
 */

import { spawn } from "node:child_process";

const PROFILES = {
  core: new Set([
    "crawl_fetch",
    "crawl_batch",
    "crawl_map",
    "crawl_extract",
    "crawl_doc",
    "crawl_search_and_fetch",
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
const child = spawn(childCmd[0], childCmd.slice(1), {
  stdio: ["pipe", "pipe", "inherit"],
  windowsHide: true,
});

const pendingToolListIds = new Set();
let idleTimer = null;
let lastActivity = Date.now();

function bumpIdle() {
  lastActivity = Date.now();
  if (idleMs > 0) {
    clearTimeout(idleTimer);
    idleTimer = setTimeout(() => {
      if (Date.now() - lastActivity >= idleMs * 0.9) {
        child.kill();
      }
    }, idleMs);
    idleTimer.unref();
  }
}

let inBuf = Buffer.alloc(0);
process.stdin.on("data", (chunk) => {
  bumpIdle();
  inBuf = Buffer.concat([inBuf, chunk]);
  let nl;
  while ((nl = inBuf.indexOf(10)) !== -1) {
    const line = inBuf.subarray(0, nl + 1);
    inBuf = inBuf.subarray(nl + 1);
    if (allowSet && line.includes("tools/list")) {
      try {
        const msg = JSON.parse(line.toString("utf8"));
        if (msg && msg.method === "tools/list" && msg.id !== undefined) {
          pendingToolListIds.add(msg.id);
        }
      } catch {
        // passthrough malformed line untouched
      }
    }
    child.stdin.write(line);
  }
});
process.stdin.on("end", () => child.stdin.end());

let outBuf = Buffer.alloc(0);
child.stdout.on("data", (chunk) => {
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
      } catch {
        // passthrough untouched
      }
    }
    process.stdout.write(line);
  }
});

child.on("exit", (code) => process.exit(code ?? 0));
process.on("SIGINT", () => child.kill("SIGINT"));
process.on("SIGTERM", () => child.kill("SIGTERM"));
