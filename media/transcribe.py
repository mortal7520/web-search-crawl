"""Local audio/video ASR router: whisper.cpp (MIT, zero CUDA DLL tax) + gated faster-whisper."""

from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from core.env import APP_ROOT, BIN_DIR

WHISPER_DIR = BIN_DIR / "whisper"


def _dll_loadable(names: tuple[str, ...]) -> bool:
    if os.name != "nt":
        return False
    for name in names:
        try:
            ctypes.WinDLL(name)
            return True
        except OSError:
            continue
    return False


def find_whisper_cpp() -> Path | None:
    candidates = [
        Path(os.environ["WSC_WHISPER_CPP"]) if os.environ.get("WSC_WHISPER_CPP") else None,
        WHISPER_DIR / "whisper-cli.exe",
        WHISPER_DIR / "main.exe",
        BIN_DIR / "whisper-cli.exe",
    ]
    w = shutil.which("whisper-cli")
    if w:
        candidates.append(Path(w))
    for c in candidates:
        if c and c.is_file():
            return c
    return None


def probe_asr_backends() -> dict[str, Any]:
    """Probe available local ASR backends honestly, verifying external CUDA 12 / cuDNN 9 DLLs."""
    w_exe = find_whisper_cpp()
    fw_installed = False
    ct2_ver = ""
    try:
        import importlib.metadata

        importlib.metadata.version("faster-whisper")
        fw_installed = True
        ct2_ver = importlib.metadata.version("ctranslate2")
    except Exception:
        fw_installed = False

    cublas_ok = _dll_loadable(("cublas64_12.dll",))
    cudnn_ok = _dll_loadable(("cudnn_ops64_9.dll", "cudnn64_9.dll"))
    cuda_ready = bool(cublas_ok and cudnn_ok)

    default_backend = "whisper_cpp"
    if w_exe is None and fw_installed:
        default_backend = "faster_whisper_gpu" if cuda_ready else "faster_whisper_cpu"

    return {
        "default_backend": default_backend,
        "whisper_cpp": {
            "available": w_exe is not None,
            "binary": str(w_exe) if w_exe else "",
            "license": "MIT",
        },
        "faster_whisper": {
            "installed": fw_installed,
            "ctranslate2_version": ct2_ver,
            "cublas12_dll": cublas_ok,
            "cudnn9_dll": cudnn_ok,
            "cuda12_cudnn9_ready": cuda_ready,
            "license": "MIT",
        },
    }


def transcribe_audio(
    audio_path: str | Path,
    *,
    model_path: str | Path | None = None,
    language: str = "auto",
    backend: str = "auto",
    timeout: float = 300.0,
) -> dict[str, Any]:
    """Transcribe a local audio file via whisper.cpp (default) or faster-whisper."""
    src = Path(audio_path).resolve()
    if not src.is_file():
        return {"ok": False, "backend": "", "text": "", "error": f"Audio file not found: {src}"}

    probe = probe_asr_backends()
    use = probe["default_backend"] if backend == "auto" else backend

    if use == "whisper_cpp":
        exe = find_whisper_cpp()
        if exe is None:
            return {
                "ok": False,
                "backend": "whisper_cpp",
                "text": "",
                "error": "whisper-cli.exe not installed under D:\\Apps\\WebSearchCrawl\\bin\\whisper",
            }
        mp = Path(model_path) if model_path else (APP_ROOT / "models" / "ggml-large-v3-turbo-q5_0.bin")
        if not mp.is_file():
            return {"ok": False, "backend": "whisper_cpp", "text": "", "error": f"GGML whisper model missing: {mp}"}
        cmd = [str(exe), "-m", str(mp), "-f", str(src), "-nt"]
        if language and language != "auto":
            cmd.extend(["-l", language])
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if proc.returncode != 0:
            return {"ok": False, "backend": "whisper_cpp", "text": "", "error": proc.stderr.strip()[:240]}
        return {"ok": True, "backend": "whisper_cpp", "text": proc.stdout.strip(), "error": ""}

    if use in ("faster_whisper", "faster_whisper_gpu", "faster_whisper_cpu"):
        try:
            from faster_whisper import WhisperModel

            device = "cuda" if (use != "faster_whisper_cpu" and probe["faster_whisper"]["cuda12_cudnn9_ready"]) else "cpu"
            compute_type = "int8_float16" if device == "cuda" else "int8"
            m_name = str(model_path or "large-v3-turbo")
            model = WhisperModel(m_name, device=device, compute_type=compute_type)
            segments, info = model.transcribe(str(src), language=None if language == "auto" else language, vad_filter=True)
            txt = "\n".join(seg.text.strip() for seg in segments if seg.text.strip())
            return {
                "ok": bool(txt),
                "backend": f"faster_whisper:{device}",
                "language": getattr(info, "language", language),
                "text": txt,
                "error": "",
            }
        except Exception as exc:
            return {"ok": False, "backend": "faster_whisper", "text": "", "error": f"{type(exc).__name__}: {exc}"}

    return {"ok": False, "backend": use, "text": "", "error": f"unsupported_asr_backend: {use}"}
