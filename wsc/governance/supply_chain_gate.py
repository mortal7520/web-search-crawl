"""Upgrade #12A — SPDX License Allowlist Firewall, `provenance.json` Verifier & CycloneDX 1.5 SBOM Exporter.

Replaces the 10-package blacklist blind spot in `scripts/license_audit.py` with:
1. Boolean SPDX `AND` vs `OR` evaluator (`MIT AND GPL-3.0` is rejected; `MPL-1.1 OR GPL-2.0` passes).
2. Transitive project dependency closure scan (from `pyproject.toml` + `provenance.json`) so unrelated
   host tools never pollute reproducible CI/developer audits.
3. Verification of `provenance.json` capsule paths & LOC budgets + CycloneDX v1.5 JSON SBOM generator.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import re
import time
import tomllib
from pathlib import Path
from typing import Any

from core.env import SRC_ROOT

BLOCKED_MODELS: dict[str, dict[str, str]] = {
    "jinaai/readerlm-v2": {"license": "CC-BY-NC-4.0", "reason": "Non-commercial weights; use NuExtract-2.0-2B/8B (MIT)."},
    "jinaai/jina-reranker-v2-base-multilingual": {"license": "CC-BY-NC-4.0", "reason": "Non-commercial weights; use Qwen3-Reranker-0.6B."},
    "jinaai/jina-reranker-v3": {"license": "CC-BY-NC-4.0", "reason": "Non-commercial weights; use Qwen3-Reranker-0.6B."},
    "jinaai/jina-reranker-v3-gguf": {"license": "CC-BY-NC-4.0", "reason": "Non-commercial weights; use Voodisss/Qwen3-Reranker-0.6B-GGUF-llama_cpp."},
    "numind/nuextract-2.0-4b": {"license": "Qwen Research License", "reason": "Base Qwen2.5-VL-3B is non-commercial; use NuExtract-2.0-2B or 8B (MIT)."},
    "qwen/qwen2.5-vl-3b-instruct": {"license": "Qwen Research License", "reason": "Use Qwen3-VL-4B/8B (Apache-2.0)."},
}

_FORBIDDEN_LICENSE_RE = re.compile(
    r"\b(?:AGPL|SSPL|CC-BY-NC|Commons\s+Clause|Business\s+Source\s+License|LicenseRef-MinerU)\b"
    r"|(?<!L)\bGPL(?:-[23](?:\.0)?|\s*v[23])\b",
    re.I,
)
_PERMISSIVE_ATOM_RE = re.compile(
    r"\b(?:MIT|Apache|BSD|ISC|PSF|Python\s+Software\s+Foundation|Unlicense|0BSD|MPL-2\.0|MPL-1\.1|LGPL|Lesser\s+General\s+Public\s+License)\b",
    re.I,
)
_REQ_NAME_RE = re.compile(r"^\s*([A-Za-z0-9_.-]+)")


def validate_model_id_allowed(model_id: str) -> None:
    norm = (model_id or "").strip().lower()
    if norm in BLOCKED_MODELS:
        b = BLOCKED_MODELS[norm]
        raise ValueError(f"Model '{model_id}' blocked by License Firewall ({b['license']}): {b['reason']}")


def is_spdx_expression_compliant(lic_expr: str) -> bool:
    """Evaluate boolean SPDX/Trove license expressions: EVERY `AND` term must be compliant; ANY `OR` term suffices."""
    cleaned = (lic_expr or "").replace("(", " ").replace(")", " ").strip()
    if not cleaned:
        return True
    for and_term in re.split(r"\s+AND\s+", cleaned, flags=re.I):
        disjuncts = re.split(r"\s+(?:OR|\|)\s+", and_term, flags=re.I)
        term_ok = False
        for atom in disjuncts:
            has_forbid = bool(_FORBIDDEN_LICENSE_RE.search(atom))
            has_perm = bool(_PERMISSIVE_ATOM_RE.search(atom))
            if not has_forbid or (has_perm and not has_forbid):
                term_ok = True
                break
        if not term_ok:
            return False
    return True


def _extract_dist_license(dist: importlib.metadata.Distribution) -> str:
    meta = dist.metadata
    if not meta:
        return "UNKNOWN"
    expr = (meta.get("License-Expression") or "").strip()
    if expr:
        return expr
    classifiers = [c for c in (meta.get_all("Classifier") or []) if c.startswith("License ::")]
    if classifiers:
        return " | ".join(c.split("::")[-1].strip() for c in classifiers)
    raw = (meta.get("License") or "").strip()
    if raw:
        first_line = raw.splitlines()[0].strip()[:120]
        if first_line and first_line.upper() != "UNKNOWN":
            return first_line
    return "UNKNOWN"


def _project_dependency_closure(repo: Path, by_name: dict[str, importlib.metadata.Distribution], prov: dict[str, Any]) -> set[str]:
    seeds: set[str] = {"web-search-crawl", "agent-reach", "primp", "browserforge"}
    seeds.update(k.lower().replace("_", "-") for k in (prov.get("quarantined_opt_in_packages") or {}))
    pyproj = repo / "pyproject.toml"
    if pyproj.is_file():
        data = tomllib.loads(pyproj.read_text(encoding="utf-8"))
        proj = data.get("project") or {}
        raw_reqs = list(proj.get("dependencies") or [])
        for grp in (proj.get("optional-dependencies") or {}).values():
            raw_reqs.extend(grp or [])
        for r in raw_reqs:
            m = _REQ_NAME_RE.match(str(r))
            if m:
                seeds.add(m.group(1).lower().replace("_", "-"))
    closure: set[str] = set()
    queue = [s for s in seeds if s in by_name]
    while queue:
        cur = queue.pop()
        if cur in closure:
            continue
        closure.add(cur)
        dist = by_name.get(cur)
        for req_s in (dist.requires or []) if dist else []:
            if "extra ==" in req_s:
                continue
            m = _REQ_NAME_RE.match(req_s)
            if m:
                dep = m.group(1).lower().replace("_", "-")
                if dep in by_name and dep not in closure:
                    queue.append(dep)
    return closure or set(by_name)


def load_provenance(root: str | Path | None = None) -> dict[str, Any]:
    repo = Path(root).resolve() if root else SRC_ROOT.resolve()
    p = repo / "provenance.json"
    if not p.is_file():
        return {"spdx_allowlist": ["MIT", "Apache-2.0", "BSD-3-Clause"], "quarantined_opt_in_packages": {}, "core_components": []}
    return json.loads(p.read_text(encoding="utf-8"))


def run_supply_chain_audit(*, strict: bool = True, root: str | Path | None = None, extra_models: list[str] | None = None, closure_only: bool = True) -> dict[str, Any]:
    repo = Path(root).resolve() if root else SRC_ROOT.resolve()
    prov = load_provenance(repo)
    quarantined = {k.lower().replace("_", "-"): v for k, v in (prov.get("quarantined_opt_in_packages") or {}).items()}

    by_name: dict[str, importlib.metadata.Distribution] = {}
    for dist in importlib.metadata.distributions():
        raw_name = (dist.metadata.get("Name") if dist.metadata else None) or ""
        norm = raw_name.strip().lower().replace("_", "-")
        if norm and norm not in by_name:
            by_name[norm] = dist

    target_names = _project_dependency_closure(repo, by_name, prov) if closure_only else set(by_name)
    blocked: list[dict[str, str]] = []
    quarantined_hits: list[dict[str, Any]] = []

    for norm in sorted(target_names):
        dist = by_name[norm]
        raw_name = (dist.metadata.get("Name") if dist.metadata else None) or norm
        lic = _extract_dist_license(dist)
        if norm in quarantined:
            quarantined_hits.append({"package": raw_name, "version": dist.version, "license": lic, **quarantined[norm]})
            continue
        if not is_spdx_expression_compliant(lic):
            blocked.append({"kind": "package", "name": raw_name, "version": dist.version, "license": lic})

    for mid in extra_models or []:
        norm_m = (mid or "").strip().lower()
        if norm_m in BLOCKED_MODELS:
            info = BLOCKED_MODELS[norm_m]
            blocked.append({"kind": "model", "name": mid, "license": info["license"], "reason": info["reason"]})

    missing_components: list[str] = [] if (repo / "provenance.json").is_file() else ["provenance.json"]
    loc_violations: list[dict[str, Any]] = []
    for comp in prov.get("core_components") or []:
        cpath = repo / str(comp.get("capsule_path") or "")
        if not cpath.is_file():
            missing_components.append(str(comp.get("id") or cpath))
            continue
        loc = len(cpath.read_text(encoding="utf-8", errors="replace").splitlines())
        max_l = int(comp.get("max_loc", 250))
        if loc > max_l:
            loc_violations.append({"id": comp.get("id"), "loc": loc, "max_loc": max_l})

    ok = len(blocked) == 0 and (not strict or (len(missing_components) == 0 and len(loc_violations) == 0))
    return {
        "ok": ok, "scanned_packages": len(target_names), "blocked": blocked,
        "quarantined_notices": quarantined_hits, "missing_provenance_components": missing_components,
        "provenance_loc_violations": loc_violations,
    }


def export_cyclonedx_sbom(out_path: str | Path | None = None) -> dict[str, Any]:
    """Generate a deterministic CycloneDX v1.5 JSON SBOM of the active Python runtime."""
    components: list[dict[str, Any]] = []
    seen: set[str] = set()
    for dist in sorted(importlib.metadata.distributions(), key=lambda d: ((d.metadata.get("Name") or "").lower() if d.metadata else "")):
        name = (dist.metadata.get("Name") if dist.metadata else None) or ""
        norm = name.strip().lower().replace("_", "-")
        if not norm or norm in seen:
            continue
        seen.add(norm)
        lic = _extract_dist_license(dist)
        components.append({"type": "library", "name": norm, "version": dist.version, "purl": f"pkg:pypi/{norm}@{dist.version}", "licenses": [{"license": {"name": lic[:120]}}]})
    raw_serial = json.dumps(components, sort_keys=True).encode("utf-8")
    sbom = {
        "bomFormat": "CycloneDX", "specVersion": "1.5", "version": 1,
        "metadata": {"timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "component": {"type": "application", "name": "web-search-crawl", "version": "3.0.0"}, "digest_sha256": hashlib.sha256(raw_serial).hexdigest()},
        "components": components,
    }
    if out_path is not None:
        p = Path(out_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(sbom, indent=2, ensure_ascii=False), encoding="utf-8")
    return sbom


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Audit installed project dependencies and capsule provenance")
    parser.add_argument("--strict", action="store_true", help="Also require manifest files and capsule size limits")
    parser.add_argument("--root", type=Path, help="Project directory containing provenance.json")
    args = parser.parse_args()
    report = run_supply_chain_audit(strict=args.strict, root=args.root)
    print(json.dumps(report, indent=2, ensure_ascii=False))
    raise SystemExit(0 if report["ok"] else 1)
