"""TDD tests for Phase 7: pdf_oxide + xberg + warm docling cascade and whisper.cpp/faster-whisper media ASR."""

from __future__ import annotations

import time
from pathlib import Path


def _write_minimal_digital_pdf(dst: Path, text: str) -> None:
    """Create a minimal valid 1-page uncompressed digital PDF with embedded Helvetica text."""
    esc = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 14 Tf 50 750 Td ({esc}) Tj ET\n".encode("ascii")
    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>\nendobj\n",
        b"4 0 obj\n<< /Length " + str(len(stream)).encode("ascii") + b" >>\nstream\n" + stream + b"endstream\nendobj\n",
        b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    dst.write_bytes(bytes(out))


def test_pdf_oxide_digital_pdf_sub_100ms_fast_path(tmp_path: Path):
    from crawl.doc_pipeline import convert_document

    pdf = tmp_path / "digital_spec.pdf"
    _write_minimal_digital_pdf(
        pdf,
        "WebSearchCrawl V2 Digital PDF Fast Path via pdf_oxide Rust engine achieves millisecond extraction speed.",
    )
    t_cold = time.perf_counter()
    res = convert_document(pdf)
    cold_ms = (time.perf_counter() - t_cold) * 1000.0
    assert res["ok"] is True
    assert res["backend"] == "pdf_oxide"
    assert "pdf_oxide Rust engine" in res["markdown"]
    assert cold_ms < 2000.0, f"pdf_oxide cold call too slow: {cold_ms:.1f} ms"

    # Warm parse latency must stay well below 50 ms (measured ~0.3 ms on host)
    t_warm = time.perf_counter()
    res2 = convert_document(pdf)
    warm_ms = (time.perf_counter() - t_warm) * 1000.0
    assert res2["ok"] is True and res2["backend"] == "pdf_oxide"
    assert warm_ms < 50.0, f"pdf_oxide warm parse too slow: {warm_ms:.1f} ms"


def test_xberg_multi_format_extraction(tmp_path: Path):
    from crawl.doc_pipeline import convert_document

    sample_html = tmp_path / "report.html"
    sample_html.write_text(
        "<html><body><h1>Quarterly Architecture</h1><p>Xberg Rust extraction handles multi-format documents.</p></body></html>",
        encoding="utf-8",
    )
    res = convert_document(sample_html, backend="xberg")
    assert res["ok"] is True
    assert res["backend"] == "xberg"
    assert "Quarterly Architecture" in res["markdown"]


def test_scanned_low_density_pdf_triggers_escalation_detector():
    from crawl.doc_pipeline import is_low_density_extraction

    assert is_low_density_extraction("", file_size_bytes=500_000) is True
    assert is_low_density_extraction("12", file_size_bytes=500_000) is True
    assert is_low_density_extraction("A" * 2000, file_size_bytes=50_000) is False


def test_media_transcribe_probe_and_cuda_dll_gate():
    from media.transcribe import probe_asr_backends

    info = probe_asr_backends()
    assert "default_backend" in info
    assert "whisper_cpp" in info
    assert "faster_whisper" in info
    # Must honestly inspect CUDA 12 / cuDNN 9 DLL readiness instead of blindly claiming GPU ready
    assert isinstance(info["faster_whisper"]["cuda12_cudnn9_ready"], bool)
