"""L4a PageIndex-inspired (MIT) hierarchical TOC tree index & reasoning retriever for long Markdown/PDF documents."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from wsc.gpu import get_sidecar
from wsc.kernel.config import ARCHIVE_DIR

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")


def build_toc_tree(markdown: str, *, doc_id: str = "", title: str = "") -> dict[str, Any]:
    """Parse a long Markdown document into a nested heading tree (ignoring fenced code comments and preserving preamble)."""
    lines = (markdown or "").splitlines()
    root: dict[str, Any] = {
        "doc_id": doc_id or hashlib.sha256((markdown or "").encode("utf-8")).hexdigest()[:16],
        "title": title or "Document",
        "total_lines": len(lines),
        "nodes": [],
    }
    flat: list[dict[str, Any]] = []
    fence_char = ""
    fence_len = 0
    for idx, line in enumerate(lines, 1):
        if fm := _FENCE_RE.match(line):
            tok = fm.group(1)
            if not fence_char:
                fence_char, fence_len = tok[0], len(tok)
            elif tok[0] == fence_char and len(tok) >= fence_len:
                fence_char, fence_len = "", 0
            continue
        if fence_char:
            continue
        if m := _HEADING_RE.match(line):
            flat.append({
                "id": f"n{len(flat) + 1}",
                "level": len(m.group(1)),
                "title": m.group(2).strip(),
                "start_line": idx,
                "end_line": len(lines),
                "summary": "",
                "children": [],
            })
    if not flat:
        flat.append({"id": "n1", "level": 1, "title": root["title"], "start_line": 1, "end_line": max(1, len(lines)), "summary": "", "children": []})
    elif flat[0]["start_line"] > 1:
        pre_text = "\n".join(lines[: flat[0]["start_line"] - 1]).strip()
        if pre_text:
            flat.insert(0, {
                "id": "n0",
                "level": 1,
                "title": "Preamble",
                "start_line": 1,
                "end_line": flat[0]["start_line"] - 1,
                "summary": "",
                "children": [],
            })

    for i, node in enumerate(flat):
        if i + 1 < len(flat):
            node["end_line"] = max(node["start_line"], flat[i + 1]["start_line"] - 1)
        body = "\n".join(lines[node["start_line"] - 1 : node["end_line"]]).strip()
        node["chars"] = len(body)
        node["summary"] = re.sub(r"\s+", " ", body)[:240]

    stack: list[dict[str, Any]] = []
    for node in flat:
        while stack and stack[-1]["level"] >= node["level"]:
            stack.pop()
        if stack:
            stack[-1]["children"].append(node)
        else:
            root["nodes"].append(node)
        stack.append(node)
    return root


def _flatten(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for n in nodes:
        out.append(n)
        out.extend(_flatten(n.get("children") or []))
    return out


def save_toc_tree(tree: dict[str, Any], *, archive_dir: Path | None = None) -> Path:
    root = (archive_dir or ARCHIVE_DIR) / "trees"
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{tree['doc_id']}.json"
    path.write_text(json.dumps(tree, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def query_toc_tree(
    markdown: str,
    query: str,
    *,
    top_k: int = 3,
    use_gpu_reasoner: bool = False,
) -> dict[str, Any]:
    """Retrieve the best sections from a long document via heading/lexical scoring + optional local RTX tree reasoning."""
    tree = build_toc_tree(markdown)
    nodes = _flatten(tree["nodes"])
    lines = (markdown or "").splitlines()
    q_toks = set(re.findall(r"[a-z0-9_]{2,}|[\u4e00-\u9fff]{2}", (query or "").lower()))

    scored: list[tuple[float, dict[str, Any]]] = []
    for n in nodes:
        hay_t = (n["title"] or "").lower()
        hay_s = (n["summary"] or "").lower()
        t_hits = sum(2.0 for t in q_toks if t in hay_t)
        s_hits = sum(1.0 for t in q_toks if t in hay_s)
        scored.append((t_hits + s_hits, n))
    scored.sort(key=lambda x: x[0], reverse=True)

    chosen = [n for _, n in scored[: max(1, top_k)]]
    reasoner = "lexical_toc"

    if use_gpu_reasoner and len(nodes) > top_k:
        try:
            sc = get_sidecar("clean", timeout=25.0)
            if sc is not None:
                compact = [{"id": n["id"], "title": n["title"], "summary": n["summary"][:120]} for n in nodes[:40]]
                prompt = (
                    f"Query: {query}\nSelect up to {top_k} section IDs from this document TOC that best answer the query.\n"
                    f"TOC: {json.dumps(compact, ensure_ascii=False)}\n"
                    'Return ONLY JSON: {"ids": ["n1", ...]}'
                )
                obj = sc.chat_json(prompt, max_tokens=160)
                if obj and isinstance(obj.get("ids"), list):
                    by_id = {n["id"]: n for n in nodes}
                    picked = [by_id[i] for i in obj["ids"] if i in by_id]
                    if picked:
                        chosen = picked[:top_k]
                        reasoner = "rtx_vulkan:toc_tree"
        except Exception:
            pass

    sections = []
    for n in chosen:
        sec_text = "\n".join(lines[n["start_line"] - 1 : n["end_line"]]).strip()
        sections.append({
            "id": n["id"],
            "title": n["title"],
            "level": n["level"],
            "start_line": n["start_line"],
            "end_line": n["end_line"],
            "text": sec_text[:4000],
        })
    return {"ok": True, "engine": f"pageindex:{reasoner}", "doc_id": tree["doc_id"], "total_sections": len(nodes), "sections": sections}
