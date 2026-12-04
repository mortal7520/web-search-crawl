"""Operations shared by the daemon JSON and MCP transports."""

from __future__ import annotations

from typing import Any


def dispatch_op(op: str, args: dict[str, Any]) -> dict[str, Any]:
    op = (op or "").strip().lower()
    if op == "ping":
        return {"ok": True, "result": {"pong": True, **args}}
    if op == "hash":
        from crawl.cond_cache import simhash64

        text = str(args.get("text") or "")
        return {"ok": True, "result": {"simhash64": simhash64(text), "len": len(text)}}
    if op == "memory_stats":
        from memory.store import get_store

        st = get_store(args.get("memory_dir"))
        return {"ok": True, "result": st.stats()}
    if op == "memory_search":
        from memory.store import get_store

        st = get_store(args.get("memory_dir"))
        return {
            "ok": True,
            "result": st.search(
                str(args.get("query") or ""),
                limit=int(args.get("limit") or 8),
                domain=args.get("domain"),
            ),
        }
    if op == "stats":
        from telemetry.ledger import summarize

        hours = float(args.get("hours") or (float(args.get("days") or 7.0) * 24.0))
        return {"ok": True, "result": summarize(window_hours=max(0.1, hours))}
    if op == "fetch":
        from crawl import crawl as C

        page = C.fetch(
            str(args.get("url") or ""),
            engine=str(args.get("engine") or "auto"),
            timeout=int(args.get("timeout") or 30),
            query=args.get("query"),
            private=bool(args.get("private", False)),
        )
        return {
            "ok": bool(page.ok()),
            "result": {
                "url": page.url,
                "engine": page.engine,
                "status": page.status,
                "title": page.title,
                "markdown": page.markdown[: int(args.get("max_chars") or 20000)],
                "elapsed": round(page.elapsed, 4),
                "error": page.error,
                "meta": page.meta,
            },
        }
    if op == "doc":
        from crawl.doc_pipeline import convert_document

        return {
            "ok": True,
            "result": convert_document(
                str(args.get("path") or ""),
                backend=str(args.get("backend") or "auto"),
                doc_deep=bool(args.get("doc_deep", False)),
            ),
        }
    if op == "warc_replay":
        from crawl.warc_store import get_warc_store

        rec = get_warc_store(args.get("warc_dir")).replay(str(args.get("url") or ""))
        return {"ok": rec is not None, "result": rec}
    if op == "extract":
        from extract.engine import extract_structured

        res = extract_structured(
            str(args.get("html") or ""),
            url=str(args.get("url") or ""),
            schema=args.get("schema") or {},
            db_path=args.get("db_path"),
        )
        return {"ok": bool(res.get("ok")), "result": res}
    if op == "watch_list":
        from watch.engine import WatchEngine

        return {"ok": True, "result": WatchEngine(args.get("db_path")).list_watches()}
    if op == "graph_search":
        from memory.graph import LocalKnowledgeGraph

        g = LocalKnowledgeGraph(args.get("db_path"))
        try:
            return {"ok": True, "result": g.query_ppr(str(args.get("query") or ""), top_k=int(args.get("limit") or 8))}
        finally:
            g.close()
    if op == "modular_fetch":
        from wsc.contracts import FetchRequest
        from wsc.pipeline import execute_modular_fetch

        out = execute_modular_fetch(
            FetchRequest(
                url=str(args.get("url") or ""),
                engine=str(args.get("engine") or "auto"),
                timeout=float(args.get("timeout") or 30),
                query=args.get("query"),
                private=bool(args.get("private", False)),
            )
        )
        return {
            "ok": bool(out.ok()),
            "result": {
                "url": out.url,
                "engine": out.engine,
                "status": out.status,
                "title": out.title,
                "markdown": out.markdown[: int(args.get("max_chars") or 20000)],
                "elapsed_ms": out.elapsed_ms,
                "error": out.error,
                "meta": out.meta,
            },
        }
    if op == "capsules":
        from wsc.registry import get_registry

        reg = get_registry()
        return {"ok": True, "result": {"capsules": reg.statuses(), "default_mcp_profile": reg.default_mcp_profile}}
    if op == "audit":
        from wsc.governance.boundary_guard import run_boundary_audit
        from wsc.governance.supply_chain_gate import run_supply_chain_audit

        b_res = run_boundary_audit()
        s_res = run_supply_chain_audit(strict=bool(args.get("strict", True)))
        return {"ok": bool(b_res["ok"] and s_res["ok"]), "result": {"boundary": b_res, "supply_chain": s_res}}
    if op == "canary":
        from wsc.governance.warc_contracts import run_offline_contracts

        c_res = run_offline_contracts()
        return {"ok": bool(c_res["ok"]), "result": c_res}
    if op == "bench_ab":
        from wsc.governance.ab_bench import run_v3_ab_benchmark

        ab_res = run_v3_ab_benchmark(iterations=int(args.get("iterations") or 25))
        return {"ok": bool(ab_res["ok"]), "result": ab_res}
    return {"ok": False, "error": f"unknown_op: {op}"}
