"""Rule-based query intent classification and bounded sub-query decomposition."""

from __future__ import annotations

import re
from typing import Any

_CODE_HINTS = re.compile(
    r"\b(?:github|repo|sdk|api|cli|mcp|pypi|npm|crate|cargo|pip|uv|bug|issue|stacktrace|traceback|"
    r"docs?|documentation|library|framework|fastapi|pydantic|tutorial|"
    r"python|rust|typescript|javascript|playwright|docker|kubernetes|sqlite|lancedb|qdrant|onnx)\b|"
    r"(?:源码|开源|仓库|接口|文档|报错|配置)",
    re.I,
)
_ACADEMIC_HINTS = re.compile(
    r"\b(?:arxiv|paper|benchmark|ablation|dataset|doi|pubmed|citation|theorem|empirical|eval)\b|"
    r"(?:论文|基准|综述|实证|实验|数据集)",
    re.I,
)
_SOCIAL_HINTS = re.compile(
    r"(?:小红书|知乎|抖音|微博|公众号|B站|b站|bilibili|twitter|reddit|推文|评论|实录|热榜|博主|大神)",
    re.I,
)
_FRESHNESS_HINTS = re.compile(
    r"\b(?:2025|2026|2027|latest|release|changelog|breaking|deprecated|outage|today|current|v\d+\.\d+)\b|"
    r"(?:最新|发布|更新|弃用|停服|停更|近期|今年|刚刚)",
    re.I,
)
_VS_SPLIT_RE = re.compile(r"\s+(?:vs\.?|versus|对比|相比|还是|and|与)\s+", re.I)


def has_cjk(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in str(text or ""))


def classify_intent(query: str) -> dict[str, Any]:
    """Classify query intent and recommend high-signal platforms without network I/O."""
    q = str(query or "").strip()
    cjk = has_cjk(q)
    fresh = bool(_FRESHNESS_HINTS.search(q))
    is_code = bool(_CODE_HINTS.search(q))
    is_acad = bool(_ACADEMIC_HINTS.search(q))
    is_soc = bool(_SOCIAL_HINTS.search(q))

    if is_soc:
        intent = "chinese_social" if cjk else "social"
        platforms = ["web", "bilibili", "x"] if cjk else ["web", "x", "reddit"]
    elif is_code and not is_acad:
        intent = "code_docs"
        platforms = ["github", "web", "hackernews"]
    elif is_acad:
        intent = "academic"
        platforms = ["papers", "huggingface", "web"]
    elif fresh:
        intent = "time_sensitive"
        platforms = ["web", "bing-cn" if cjk else "hackernews"]
    else:
        intent = "general_web"
        platforms = ["web", "bing-cn" if cjk else "wikipedia"]

    return {
        "intent": intent,
        "has_cjk": cjk,
        "freshness_sensitive": fresh,
        "suggested_platforms": platforms,
    }


def decompose_query(query: str, *, max_subqueries: int = 3) -> list[str]:
    """Deterministically split comparison or multi-clause queries up to `max_subqueries`."""
    q = re.sub(r"\s+", " ", str(query or "")).strip()
    if not q or max_subqueries <= 1:
        return [q] if q else []

    out: list[str] = [q]
    if _VS_SPLIT_RE.search(q):
        parts = [p.strip(" ,;，；。.?") for p in _VS_SPLIT_RE.split(q) if p.strip()]
        if len(parts) >= 2:
            for p in parts:
                if len(p) >= 3 and p.lower() != q.lower() and p not in out:
                    out.append(p)
                    if len(out) >= max_subqueries:
                        break
    elif ";" in q or "；" in q:
        for p in re.split(r"[;；]+", q):
            cand = p.strip()
            if len(cand) >= 4 and cand not in out:
                out.append(cand)
                if len(out) >= max_subqueries:
                    break
    return out[:max_subqueries]
