"""Governance & audit runner backed directly by official Rust `tach check` + `tach check-external`, strict SPDX/Trove License Firewall (0 GPL/AGPL/EPL/CC-BY-NC), and Spec-vs-Status receipts."""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import re
import time
from pathlib import Path
from typing import Any

from wsc.config import SRC_ROOT, STATUS_DIR, find_bin, load_modules, run_cmd

_FORBIDDEN_LIC_RE = re.compile(
    r"\b(?:AGPL(?:v?[23]\+?|-[23](?:\.0)?)?|Affero\s+General\s+Public\s+License"
    r"|EPL(?:-[12](?:\.0)?)?|Eclipse\s+Public\s+License"
    r"|SSPL|CC-BY-NC|Commons\s+Clause|Business\s+Source\s+License)\b"
    r"|(?<!Lesser\s)\bGNU\s+General\s+Public\s+License\b"
    r"|(?<!L)\bGPL(?:-[23](?:\.0)?|\s*v[23]\+?)\b",
    re.I,
)
_PERMISSIVE_RE = re.compile(
    r"\b(?:MIT|Apache|BSD|ISC|PSF|Python\s+Software\s+Foundation|Unlicense|0BSD|MPL-2\.0|MPL-1\.1|LGPL|Lesser\s+General\s+Public\s+License)\b",
    re.I,
)
_GENERIC_TROVE = frozenset({"osi approved", "other/proprietary license", "dfsg approved"})
_QUARANTINED_OPT_IN = frozenset({"gallery-dl", "mutagen", "zendriver"})


def is_license_compliant(expr: str) -> bool:
    """Boolean SPDX/Trove check: blocks AGPLv3, EPL, bare GPL, and `OSI Approved | GPLv3` dual-classifier bypasses."""
    cleaned = (expr or "").replace("(", " ").replace(")", " ").strip()
    if not cleaned:
        return True
    for and_term in re.split(r"\s+AND\s+", cleaned, flags=re.I):
        disjuncts = [a.strip() for a in re.split(r"\s+(?:OR|\|)\s+", and_term, flags=re.I) if a.strip()]
        if not disjuncts:
            continue
        any_bad = any(_FORBIDDEN_LIC_RE.search(a) for a in disjuncts)
        if not any((not _FORBIDDEN_LIC_RE.search(a)) and (not any_bad or _PERMISSIVE_RE.search(a)) for a in disjuncts):
            return False
    return True


def _dist_license(meta: Any) -> str:
    if expr := (meta.get("License-Expression") or "").strip():
        return expr
    cls = [c.split("::")[-1].strip() for c in (meta.get_all("Classifier") or []) if c.startswith("License ::")]
    specific = [c for c in cls if c.lower() not in _GENERIC_TROVE]
    if specific:
        return " | ".join(specific)
    if cls:
        return " | ".join(cls)
    raw = (meta.get("License") or "").strip()
    return raw.splitlines()[0].strip()[:120] if raw and raw.upper() != "UNKNOWN" else "UNKNOWN"


def run_tach_check(repo: Path | None = None) -> dict[str, Any]:
    """Run REAL official Rust `tach check` + `tach check-external` against `tach.toml`."""
    root = repo or SRC_ROOT
    exe = find_bin("tach.exe", "tach")
    if not exe:
        return {"ok": False, "tool": "tach", "error": "tach CLI not installed (uv pip install tach)"}
    rc1, out1, err1 = run_cmd([exe, "check"], cwd=root, timeout=30.0)
    rc2, out2, err2 = run_cmd([exe, "check-external"], cwd=root, timeout=30.0)
    msg = "\n".join(
        s for s in (
            out1.decode("utf-8", "replace").strip(),
            err1.decode("utf-8", "replace").strip(),
            out2.decode("utf-8", "replace").strip(),
            err2.decode("utf-8", "replace").strip(),
        )
        if s
    )
    return {"ok": rc1 == 0 and rc2 == 0, "tool": "tach", "check_rc": rc1, "external_rc": rc2, "output": msg[:800]}


def run_license_audit() -> dict[str, Any]:
    """Audit installed Python packages against the strict zero-GPL/AGPL/EPL/CC-BY-NC License Firewall."""
    blocked: list[dict[str, str]] = []
    quarantined: list[dict[str, str]] = []
    scanned = 0
    for dist in importlib.metadata.distributions():
        meta = dist.metadata
        name = (meta.get("Name") or "").strip()
        if not name:
            continue
        scanned += 1
        norm = name.lower().replace("_", "-")
        lic = _dist_license(meta)
        if not is_license_compliant(lic):
            rec = {"package": name, "version": dist.version, "license": lic}
            if norm in _QUARANTINED_OPT_IN:
                quarantined.append(rec)
            else:
                blocked.append(rec)
    return {"ok": len(blocked) == 0, "scanned": scanned, "blocked": blocked, "quarantined_opt_in": quarantined}


def run_full_audit(*, write_receipt: bool = True) -> dict[str, Any]:
    """Run official `tach check` + `tach check-external` + SPDX license audit + out-of-tree Spec-vs-Status receipt."""
    tach_res = run_tach_check()
    lic_res = run_license_audit()
    mods = load_modules()
    spec_path = SRC_ROOT / "modules.toml"
    spec_sha = hashlib.sha256(spec_path.read_bytes()).hexdigest()[:16] if spec_path.is_file() else ""
    report = {
        "ok": bool(tach_res.get("ok")) and bool(lic_res.get("ok")),
        "schema_version": "4.0",
        "observed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "modules_spec_sha256": spec_sha,
        "active_modules": sorted(k for k, v in mods.items() if v["enabled"]),
        "detached_modules": sorted(k for k, v in mods.items() if not v["enabled"]),
        "tach": tach_res,
        "licenses": lic_res,
    }
    if write_receipt:
        try:
            STATUS_DIR.mkdir(parents=True, exist_ok=True)
            (STATUS_DIR / "audit_receipt.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass
    return report
