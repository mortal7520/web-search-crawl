"""L4c Governance & Audit runner (`tach check` + `tach check-external`, strict SPDX License Firewall, module contract/tombstone verification, and out-of-tree Spec-vs-Status receipt)."""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import re
import time
from pathlib import Path
from typing import Any

from wsc.kernel.config import SRC_ROOT, STATUS_DIR, find_bin, run_cmd
from wsc.kernel.registry import append_changelog, check_tombstones, last_spec_error, load_modules

_FORBIDDEN_LIC_RE = re.compile(
    r"\b(?:AGPL(?:v?[23]\+?|-[23](?:\.0)?)?|Affero\s+General\s+Public\s+License"
    r"|EPL(?:-[12](?:\.0)?)?|Eclipse\s+Public\s+License"
    r"|EUPL(?:-[12](?:\.[0-2])?)?|OSL-3\.0|CPAL"
    r"|SSPL|CC-BY-NC|Commons\s+Clause|Business\s+Source\s+License)\b"
    r"|(?<!Lesser\s)\bGNU\s+General\s+Public\s+License\b"
    r"|(?<!L)\bGPL(?:-[23](?:\.0)?|\s*v?[23]\+?)?\b",
    re.I,
)
_PERMISSIVE_RE = re.compile(
    r"\b(?:MIT|Apache|BSD|ISC|PSF|Python\s+Software\s+Foundation|Unlicense|0BSD|MPL-2\.0|MPL-1\.1|LGPL|Lesser\s+General\s+Public\s+License)\b",
    re.I,
)
_GENERIC_TROVE = frozenset({"osi approved", "other/proprietary license", "dfsg approved"})
_QUARANTINED_OPT_IN = frozenset({"gallery-dl", "mutagen", "zendriver"})


def is_license_compliant(expr: str) -> bool:
    """Boolean SPDX/Trove firewall blocking AGPL, GPL (including bare GPL), EPL, EUPL, OSL-3.0, CPAL, SSPL, and CC-BY-NC."""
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
    """Run official Rust `tach check` + `tach check-external` against `tach.toml`."""
    root = repo or SRC_ROOT
    exe = find_bin("tach.exe", "tach")
    if not exe:
        return {"ok": False, "tool": "tach", "error": "tach CLI not installed"}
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
    unknown_pkgs: list[str] = []
    seen: set[tuple[str, str]] = set()
    for dist in importlib.metadata.distributions():
        meta = dist.metadata
        name = (meta.get("Name") or "").strip()
        if not name:
            continue
        norm = name.lower().replace("_", "-")
        if (norm, dist.version) in seen:
            continue
        seen.add((norm, dist.version))
        lic = _dist_license(meta)
        if lic == "UNKNOWN":
            unknown_pkgs.append(f"{name}=={dist.version}")
            continue
        if not is_license_compliant(lic):
            rec = {"package": name, "version": dist.version, "license": lic}
            if norm in _QUARANTINED_OPT_IN:
                quarantined.append(rec)
            else:
                blocked.append(rec)
    return {
        "ok": len(blocked) == 0,
        "scanned": len(seen),
        "unknown_metadata": len(unknown_pkgs),
        "unknown_sample": sorted(unknown_pkgs)[:10],
        "blocked": blocked,
        "quarantined_opt_in": quarantined,
    }


def run_provenance_audit(repo: Path | None = None) -> dict[str, Any]:
    """Validate `provenance.json` schema, pinned engine upstreams, and strict `spdx_allowlist` compliance."""
    root = repo or SRC_ROOT
    p = root / "provenance.json"
    if not p.is_file():
        return {"ok": False, "error": "provenance.json missing", "engines": 0, "violations": []}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"ok": False, "error": f"invalid provenance.json: {exc}", "engines": 0, "violations": []}
    if not isinstance(data, dict):
        return {"ok": False, "error": "provenance.json root must be object", "engines": 0, "violations": []}

    violations: list[dict[str, str]] = []
    allowlist_raw = data.get("spdx_allowlist")
    allowed_set: set[str] = set()
    if not isinstance(allowlist_raw, list) or not allowlist_raw:
        violations.append({"scope": "spdx_allowlist", "issue": "missing or empty spdx_allowlist"})
    else:
        for lic in allowlist_raw:
            tok = str(lic or "").strip()
            if not tok:
                violations.append({"scope": "spdx_allowlist", "issue": "empty license entry in spdx_allowlist"})
            elif not is_license_compliant(tok):
                violations.append({"scope": "spdx_allowlist", "issue": f"forbidden license in allowlist: {tok}"})
            else:
                allowed_set.add(tok.lower())

    engines = data.get("oss_engines")
    if not isinstance(engines, list) or not engines:
        violations.append({"scope": "oss_engines", "issue": "missing or empty oss_engines"})
        engines = []
    for entry in engines:
        if not isinstance(entry, dict):
            violations.append({"scope": "oss_engines", "issue": "non-object entry"})
            continue
        mod = str(entry.get("module") or "").strip()
        spdx = str(entry.get("spdx") or "").strip()
        upstream = entry.get("upstream")
        if not mod or not spdx:
            violations.append({"scope": mod or "unknown", "issue": "missing module or spdx"})
            continue
        if not isinstance(upstream, list) or not any(str(u).strip() for u in upstream):
            violations.append({"scope": mod, "issue": "missing or empty upstream list"})
        else:
            unpinned = [str(u).strip() for u in upstream if "@" not in str(u) or not str(u).split("@", 1)[1].strip()]
            if unpinned:
                violations.append({"scope": mod, "issue": f"unpinned upstream entries (require name@version): {unpinned}"})
        if not is_license_compliant(spdx):
            violations.append({"scope": mod, "issue": f"forbidden SPDX expression: {spdx}"})
        elif allowed_set:
            tokens = [t.strip("() ").lower() for t in re.split(r"\s+(?:AND|OR|\|)\s+", spdx, flags=re.I) if t.strip("() ")]
            disallowed = [t for t in tokens if t not in allowed_set]
            if disallowed:
                violations.append({"scope": mod, "issue": f"SPDX tokens outside spdx_allowlist: {disallowed}"})

    schema = str(data.get("schema_version") or "")
    if not schema.startswith("4."):
        violations.append({"scope": "schema_version", "issue": f"unexpected schema_version: {schema!r}"})

    return {
        "ok": len(violations) == 0,
        "schema_version": schema,
        "engines": len(engines),
        "violations": violations,
    }


def _file_sha16(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()[:16] if p.is_file() else ""


def _source_tree_fingerprint(root: Path) -> str:
    """Fast deterministic fingerprint of `wsc/**/*.py` mtimes/sizes + installed distribution set (invalidates cached audit on code or dep edits)."""
    h = hashlib.sha256()
    wsc_dir = root / "wsc"
    if wsc_dir.is_dir():
        for py in sorted(wsc_dir.rglob("*.py"), key=lambda p: str(p).lower()):
            try:
                st = py.stat()
                h.update(f"{py.relative_to(root).as_posix()}:{st.st_mtime_ns}:{st.st_size}\n".encode("utf-8"))
            except OSError:
                continue
    dist_sig = sorted(
        f"{(d.metadata.get('Name') or '').lower()}=={d.version}"
        for d in importlib.metadata.distributions()
        if d.metadata.get("Name")
    )
    h.update(("\n".join(dist_sig)).encode("utf-8"))
    return h.hexdigest()[:16]


def run_full_audit(*, write_receipt: bool = True, repo: Path | None = None) -> dict[str, Any]:
    """Run official `tach check` + `tach check-external` + SPDX firewall + provenance.json + module contracts + tombstones + out-of-tree receipt."""
    root = repo or SRC_ROOT
    tach_res = run_tach_check(root)
    lic_res = run_license_audit()
    prov_res = run_provenance_audit(root)
    mods = load_modules(repo_root=root)
    spec_err = last_spec_error()
    if not spec_err and (not mods or "kernel_core" not in mods):
        spec_err = "ValueError: missing required baseline module 'kernel_core' in modules.toml"
    resurrected = check_tombstones(repo_root=root)
    missing_contracts = {k: v["missing_paths"] for k, v in mods.items() if v.get("state") == "MISSING_CONTRACT"}
    spec_sha = _file_sha16(root / "modules.toml")
    prov_sha = _file_sha16(root / "provenance.json")
    tach_sha = _file_sha16(root / "tach.toml")
    src_fp = _source_tree_fingerprint(root)
    report = {
        "ok": bool(tach_res.get("ok"))
        and bool(lic_res.get("ok"))
        and bool(prov_res.get("ok"))
        and bool(mods)
        and ("kernel_core" in mods)
        and not spec_err
        and not resurrected
        and not missing_contracts,
        "schema_version": "4.2",
        "observed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "repo_root": str(root.resolve()),
        "modules_spec_sha256": spec_sha,
        "provenance_sha256": prov_sha,
        "tach_sha256": tach_sha,
        "source_deps_sha256": src_fp,
        "spec_error": spec_err,
        "active_modules": sorted(k for k, v in mods.items() if v["state"] == "ACTIVE"),
        "degraded_modules": sorted(k for k, v in mods.items() if v["state"] == "DEGRADED"),
        "detached_modules": sorted(k for k, v in mods.items() if v["state"] == "DETACHED"),
        "missing_contracts": missing_contracts,
        "resurrected_tombstones": resurrected,
        "tach": tach_res,
        "licenses": lic_res,
        "provenance": prov_res,
    }
    if write_receipt:
        try:
            STATUS_DIR.mkdir(parents=True, exist_ok=True)
            (STATUS_DIR / "audit_receipt.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            append_changelog({"event": "audit", "ok": report["ok"], "spec_sha256": spec_sha})
        except OSError:
            pass
    return report


def load_or_run_audit(*, max_age_sec: float = 300.0, repo: Path | None = None) -> dict[str, Any]:
    """Return a fresh out-of-tree `audit_receipt.json` cache when configs, `wsc/**/*.py`, installed deps, and `repo` are unchanged."""
    root = repo or SRC_ROOT
    receipt_path = STATUS_DIR / "audit_receipt.json"
    try:
        if receipt_path.is_file() and (time.time() - receipt_path.stat().st_mtime) <= max_age_sec:
            cached = json.loads(receipt_path.read_text(encoding="utf-8"))
            if (
                isinstance(cached, dict)
                and cached.get("repo_root") == str(root.resolve())
                and cached.get("modules_spec_sha256") == _file_sha16(root / "modules.toml")
                and cached.get("provenance_sha256") == _file_sha16(root / "provenance.json")
                and cached.get("tach_sha256") == _file_sha16(root / "tach.toml")
                and cached.get("source_deps_sha256") == _source_tree_fingerprint(root)
            ):
                cached["cached_receipt"] = True
                return cached
    except (OSError, ValueError):
        pass
    return run_full_audit(write_receipt=True, repo=root)
