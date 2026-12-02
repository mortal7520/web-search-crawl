#!/usr/bin/env python3
"""Real host V2 speedup & physical NTFS footprint verification benchmark."""

from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.env import APP_ROOT, BIN_DIR, VENV_DIR
from crawl.cond_cache import simhash64, xxh3_64_hex
from crawl.doc_pipeline import convert_document
from crawl.models import fast_html_to_markdown
from crawl.warc_store import WarcArchiveStore
from daemon.server import WarmDaemon
from gpu.llama_sidecar import probe_vulkan_devices
from scripts.slim_and_compact import _active_measurement_roots, measure_physical_tree

# Verified pre-V2 host baselines measured on 2026-12-01/02
BASELINES = {
    "crawl_help_ms": 169.7,
    "full_heavy_import_ms": 1881.3,
    "lancedb_import_ms": 1155.7,
    "simhash64_py_ms": 8.81,
    "trafilatura_page_ms": 4.42,
    "docling_cold_pdf_ms": 10000.0,
    "phys_alloc_before_mib": 10287.45,
}


def _make_digital_pdf(dst: Path) -> None:
    text = "WebSearchCrawl V2 benchmark digital PDF parsed by pdf_oxide Rust engine in sub-millisecond latency."
    stream = f"BT /F1 12 Tf 50 750 Td ({text}) Tj ET\n".encode("ascii")
    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>\nendobj\n",
        b"4 0 obj\n<< /Length " + str(len(stream)).encode("ascii") + b" >>\nstream\n" + stream + b"endstream\nendobj\n",
        b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offs = [0]
    for obj in objs:
        offs.append(len(out))
        out.extend(obj)
    xref = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for o in offs[1:]:
        out.extend(f"{o:010d} 00000 n \n".encode("ascii"))
    out.extend(f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii"))
    dst.write_bytes(bytes(out))


def _measure_import_ms(mod: str) -> float:
    py = str(VENV_DIR / "Scripts" / "python.exe")
    code = f"import time; t0=time.perf_counter(); import {mod}; print(round((time.perf_counter()-t0)*1000, 3))"
    res = subprocess.run([py, "-c", code], capture_output=True, text=True, timeout=30, check=True)
    return float(res.stdout.strip().splitlines()[-1])


def main() -> int:
    report: dict = {"baselines": BASELINES, "measured_v2": {}}

    # 1. Go thin CLI --help & warm daemon dispatch
    wsc_exe = BIN_DIR / "wsc.exe"
    help_times = []
    for _ in range(7):
        t0 = time.perf_counter()
        subprocess.run([str(wsc_exe), "--help"], capture_output=True, check=True)
        help_times.append((time.perf_counter() - t0) * 1000.0)
    help_warm_med = round(statistics.median(help_times[1:]), 2)

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        st_file = tmp / "daemon.json"
        d = WarmDaemon(state_file=st_file, idle_timeout_sec=30.0)
        info = d.start()
        try:
            import urllib.request

            url = f"http://127.0.0.1:{info['port']}/v1/dispatch"
            hdrs = {"Authorization": f"Bearer {info['token']}", "Content-Type": "application/json"}
            payload = json.dumps({"op": "ping", "args": {"echo": "bench"}}).encode("utf-8")
            ipc_times = []
            for _ in range(30):
                t0 = time.perf_counter()
                req = urllib.request.Request(url, data=payload, headers=hdrs, method="POST")
                with urllib.request.urlopen(req, timeout=5) as resp:
                    resp.read()
                ipc_times.append((time.perf_counter() - t0) * 1000.0)
            ipc_med = round(statistics.median(ipc_times[5:]), 3)
        finally:
            d.stop()

        # 2. XXH3 & accelerated simhash64 (2000 tokens)
        big_text = " ".join(f"word{i} 中文架构性能测试" for i in range(500))
        t0 = time.perf_counter()
        for _ in range(500):
            xxh3_64_hex(big_text)
        xxh3_ms = round(((time.perf_counter() - t0) * 1000.0) / 500.0, 5)

        t0 = time.perf_counter()
        for _ in range(50):
            simhash64(big_text)
        simhash_ms = round(((time.perf_counter() - t0) * 1000.0) / 50.0, 3)

        # 3. selectolax + Rust html-to-markdown (10 KB page)
        html_page = "<html><body><nav>Nav Menu</nav><main><article><h1>Title</h1>" + (
            "<p>Rust prebuilt wheels provide deterministic high-throughput HTML pruning and Markdown conversion.</p>" * 90
        ) + "</article></main><footer>Footer</footer></body></html>"
        fast_html_to_markdown(html_page)  # warm imports
        t0 = time.perf_counter()
        for _ in range(40):
            fast_html_to_markdown(html_page)
        html_md_ms = round(((time.perf_counter() - t0) * 1000.0) / 40.0, 3)

        # 4. pdf_oxide digital PDF
        pdf_p = tmp / "bench.pdf"
        _make_digital_pdf(pdf_p)
        convert_document(pdf_p)  # warm
        t0 = time.perf_counter()
        for _ in range(30):
            r = convert_document(pdf_p)
            assert r["ok"] and r["backend"] == "pdf_oxide"
        pdf_ms = round(((time.perf_counter() - t0) * 1000.0) / 30.0, 3)

        # 5. WARC deterministic offline replay
        ws = WarcArchiveStore(tmp / "warc")
        try:
            ws.archive_response(url="https://bench.example.org/p", status=200, headers={"Content-Type": "text/html"}, body=html_page.encode("utf-8"))
            t0 = time.perf_counter()
            for _ in range(30):
                rep = ws.replay("https://bench.example.org/p")
                assert rep and rep["verified_digest"]
            warc_ms = round(((time.perf_counter() - t0) * 1000.0) / 30.0, 3)
        finally:
            ws.close()

    # 6. Fresh import times of V2 vector/doc wheels vs old lancedb (1,155.7 ms)
    imp_sqlite_vec = _measure_import_ms("sqlite_vec")
    imp_usearch = _measure_import_ms("usearch")
    imp_pdf_oxide = _measure_import_ms("pdf_oxide")

    # 7. Real physical NTFS footprint
    footprint = measure_physical_tree(_active_measurement_roots(APP_ROOT))
    vulkan = probe_vulkan_devices()

    report["measured_v2"] = {
        "go_wsc_help_cold1_ms": round(help_times[0], 2),
        "go_wsc_help_warm_median_ms": help_warm_med,
        "go_help_speedup_vs_py": round(BASELINES["crawl_help_ms"] / max(0.1, help_warm_med), 1),
        "warm_daemon_ipc_median_ms": ipc_med,
        "warm_ipc_speedup_vs_heavy_import": round(BASELINES["full_heavy_import_ms"] / max(0.05, ipc_med), 1),
        "xxh3_20kb_ms": xxh3_ms,
        "simhash64_ms": simhash_ms,
        "simhash_speedup": round(BASELINES["simhash64_py_ms"] / max(0.01, simhash_ms), 1),
        "selectolax_rust_html2md_10kb_ms": html_md_ms,
        "html2md_speedup_vs_trafilatura": round(BASELINES["trafilatura_page_ms"] / max(0.01, html_md_ms), 1),
        "pdf_oxide_digital_pdf_ms": pdf_ms,
        "pdf_speedup_vs_cold_docling": round(BASELINES["docling_cold_pdf_ms"] / max(0.05, pdf_ms), 1),
        "warc_offline_replay_ms": warc_ms,
        "import_sqlite_vec_ms": imp_sqlite_vec,
        "import_usearch_ms": imp_usearch,
        "import_pdf_oxide_ms": imp_pdf_oxide,
        "vector_import_speedup_vs_lancedb": round(BASELINES["lancedb_import_ms"] / max(0.1, imp_sqlite_vec), 1),
        "footprint_phys_alloc_mib": footprint["phys_alloc_mib"],
        "footprint_reduction_pct": round(
            (BASELINES["phys_alloc_before_mib"] - footprint["phys_alloc_mib"]) / BASELINES["phys_alloc_before_mib"] * 100.0,
            2,
        ),
        "footprint_under_50pct": footprint["phys_alloc_mib"] <= BASELINES["phys_alloc_before_mib"] * 0.5,
        "vulkan_rtx5070ti": vulkan,
    }
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
