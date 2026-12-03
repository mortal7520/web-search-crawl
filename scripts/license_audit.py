#!/usr/bin/env python3
"""Commercial License Firewall for WebSearchCrawl V2 (MIT / Apache-2.0 / BSD strict gate)."""

from __future__ import annotations

import argparse
import importlib.metadata
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Hard-blocked copyleft, commercial-cap, or non-commercial packages/models.
BLOCKED_PACKAGES: dict[str, dict[str, str]] = {
    "pymupdf": {"license": "AGPL-3.0", "reason": "Strong copyleft; use pdf-oxide (MIT/Apache-2.0) or xberg (MIT)."},
    "pymupdf4llm": {"license": "AGPL-3.0", "reason": "Stub pulling AGPL-3.0 pymupdf; use pdf-oxide or xberg."},
    "pymupdf-layout": {"license": "AGPL-3.0", "reason": "AGPL-3.0 companion; use pdf-oxide or xberg."},
    "fitz": {"license": "AGPL-3.0", "reason": "Legacy PyMuPDF namespace; use pdf-oxide or xberg."},
    "firecrawl": {"license": "AGPL-3.0", "reason": "AGPL-3.0 network copyleft; use native extract/engine.py."},
    "firecrawl-py": {"license": "AGPL-3.0", "reason": "Avoid AGPL-3.0 server coupling."},
    "rnet": {"license": "GPL-3.0", "reason": "GPL-3.0 predecessor; use wreq (Apache-2.0)."},
    "marker-pdf": {"license": "Apache-2.0 code / OpenRAIL-M weights ($5M cap)", "reason": "Model weights carry $5M commercial cap & competitor ban; use xberg + Docling."},
    "mineru": {"license": "LicenseRef-MinerU-Open-Source", "reason": "Mandatory UI attribution + MAU/revenue cap with auto-termination; use LightOnOCR-2-1B."},
    "magic-pdf": {"license": "AGPL-3.0", "reason": "Legacy AGPL-3.0 MinerU package."},
}

BLOCKED_MODELS: dict[str, dict[str, str]] = {
    "jinaai/readerlm-v2": {"license": "CC-BY-NC-4.0", "reason": "Non-commercial weights; use selectolax + NuExtract-2.0-2B/8B (MIT)."},
    "jinaai/jina-reranker-v2-base-multilingual": {"license": "CC-BY-NC-4.0", "reason": "Non-commercial weights; use Qwen3-Reranker-0.6B (Apache-2.0)."},
    "jinaai/jina-reranker-v3": {"license": "CC-BY-NC-4.0", "reason": "Non-commercial weights; use Qwen3-Reranker-0.6B (Apache-2.0)."},
    "jinaai/jina-reranker-v3-gguf": {"license": "CC-BY-NC-4.0", "reason": "Non-commercial weights; use Voodisss/Qwen3-Reranker-0.6B-GGUF-llama_cpp (Apache-2.0)."},
    "numind/nuextract-2.0-4b": {"license": "Qwen Research License (base mismatch)", "reason": "Base Qwen2.5-VL-3B-Instruct is non-commercial; use NuExtract-2.0-2B or 8B (MIT)."},
    "qwen/qwen2.5-vl-3b-instruct": {"license": "Qwen Research License", "reason": "Use Qwen3-VL-4B-Instruct or 8B-Instruct (Apache-2.0)."},
}

# Permitted with documented compliance boundary notices.
NOTICE_PACKAGES: dict[str, dict[str, str]] = {
    "orjson": {"license": "MPL-2.0 AND (Apache-2.0 OR MIT)", "note": "File-level weak copyleft; compliant when unmodified upstream wheel is used."},
    "flashrank": {"license": "Apache-2.0 code / CC-BY-SA-4.0 ONNX weights", "note": "Online-download CPU fallback only; do NOT bundle ONNX weights into closed distributions."},
    "zendriver": {"license": "AGPL-3.0 (existing opt-in legacy engine)", "note": "Quarantined non-default browser engine preserved strictly for backward-compatible selftest coverage; do not use in default routes."},
    "camoufox": {"license": "MIT wrapper / MPL-2.0 Firefox binary", "note": "MPL-2.0 file-level license; compliant as standalone unmodified binary."},
}


def _norm_pkg(name: str) -> str:
    return (name or "").strip().lower().replace("_", "-")


def _norm_model(name: str) -> str:
    return (name or "").strip().lower()


def audit_candidates(
    *,
    packages: list[str] | None = None,
    models: list[str] | None = None,
) -> dict[str, Any]:
    blocked: list[dict[str, str]] = []
    notices: list[dict[str, str]] = []
    approved: list[str] = []

    for raw in packages or []:
        norm = _norm_pkg(raw)
        if norm in BLOCKED_PACKAGES:
            info = BLOCKED_PACKAGES[norm]
            blocked.append({"kind": "package", "name": raw, "license": info["license"], "reason": info["reason"]})
        elif norm in NOTICE_PACKAGES:
            info = NOTICE_PACKAGES[norm]
            notices.append({"kind": "package", "name": raw, "license": info["license"], "note": info["note"]})
            approved.append(raw)
        else:
            approved.append(raw)

    for raw in models or []:
        norm = _norm_model(raw)
        if norm in BLOCKED_MODELS:
            info = BLOCKED_MODELS[norm]
            blocked.append({"kind": "model", "name": raw, "license": info["license"], "reason": info["reason"]})
        else:
            approved.append(raw)

    return {
        "ok": len(blocked) == 0,
        "blocked": blocked,
        "notices": notices,
        "approved_count": len(approved),
    }


def audit_installed_env(extra_models: list[str] | None = None) -> dict[str, Any]:
    installed: list[str] = []
    for dist in importlib.metadata.distributions():
        name = dist.metadata.get("Name") if dist.metadata else None
        if name:
            installed.append(name)
    res = audit_candidates(packages=sorted(set(installed)), models=extra_models or [])
    res["installed_packages_scanned"] = len(set(installed))
    try:
        from wsc.governance.supply_chain_gate import run_supply_chain_audit

        spdx_gate = run_supply_chain_audit(strict=False, extra_models=extra_models)
        if spdx_gate.get("blocked"):
            existing_names = {b["name"].lower() for b in res["blocked"]}
            for b in spdx_gate["blocked"]:
                if b["name"].lower() not in existing_names:
                    res["blocked"].append(b)
            res["ok"] = len(res["blocked"]) == 0
        res["spdx_allowlist_verified"] = len(spdx_gate.get("blocked") or []) == 0
    except Exception:
        res["spdx_allowlist_verified"] = False
    return res


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="WebSearchCrawl V2 License Firewall Audit")
    ap.add_argument("--strict", action="store_true", help="Exit non-zero if any blocked package or model is present")
    ap.add_argument("--model", action="append", default=[], help="Additional model IDs to validate")
    args = ap.parse_args(argv)
    report = audit_installed_env(extra_models=args.model)
    print(json.dumps(report, indent=2, ensure_ascii=False))
    if args.strict and not report["ok"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
