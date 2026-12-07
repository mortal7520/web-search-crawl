"""L4c Offline deterministic WARC golden-fixture contract verifier (depends strictly on L0 `wsc.kernel`)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from wsc.kernel.archive import replay_url


def run_warc_contract(
    warc_path: str | Path,
    *,
    target_url: str | None = None,
    expected_status: int = 200,
    require_substrings: list[str] | None = None,
    forbid_substrings: list[str] | None = None,
    min_chars: int = 1,
) -> dict[str, Any]:
    """Verify the latest matching record in an ISO 28500 `.warc`/`.warc.gz` golden fixture 100% offline."""
    p = Path(warc_path)
    if not p.is_file():
        return {
            "ok": False,
            "warc_path": str(p),
            "errors": [f"warc fixture not found: {p}"],
            "missing_substrings": list(require_substrings or []),
            "forbidden_hits": [],
        }

    try:
        records = replay_url(p, target_url=target_url)
    except Exception as exc:
        return {
            "ok": False,
            "warc_path": str(p),
            "errors": [f"corrupt or unreadable WARC archive: {type(exc).__name__}: {exc}"],
            "missing_substrings": list(require_substrings or []),
            "forbidden_hits": [],
        }

    if not records:
        return {
            "ok": False,
            "warc_path": str(p),
            "errors": [f"no matching WARC response record for target_url={target_url!r}"],
            "missing_substrings": list(require_substrings or []),
            "forbidden_hits": [],
        }

    rec = records[-1]
    body = str(rec.get("body") or "")
    status = int(rec.get("status") or 0)
    truncated = bool(rec.get("truncated"))
    errors: list[str] = []
    if status != int(expected_status):
        errors.append(f"status mismatch: got {status}, expected {expected_status}")
    if len(body) < int(min_chars):
        errors.append(f"body too short: got {len(body)} chars, expected >= {min_chars}")

    missing = [s for s in (require_substrings or []) if s and s not in body]
    if missing:
        errors.append(f"missing required substrings: {missing}")

    forbidden = [s for s in (forbid_substrings or []) if s and s in body]
    if forbidden:
        errors.append(f"forbidden substrings present: {forbidden}")
    if truncated and (forbid_substrings or []):
        errors.append("record body truncated; cannot guarantee forbid_substrings absence in truncated tail")

    return {
        "ok": len(errors) == 0,
        "warc_path": str(p),
        "matched_url": str(rec.get("url") or ""),
        "records_matched": len(records),
        "status": status,
        "body_chars": len(body),
        "truncated": truncated,
        "missing_substrings": missing,
        "forbidden_hits": forbidden,
        "errors": errors,
    }
