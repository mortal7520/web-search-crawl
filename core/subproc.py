"""Cross-platform bounded subprocess runner and process-tree termination."""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import tempfile
import threading
import time
from typing import Callable


def _win_taskkill() -> str:
    sys_root = os.environ.get("SystemRoot") or r"C:\Windows"
    cand = os.path.join(sys_root, "System32", "taskkill.exe")
    return cand if os.path.isfile(cand) else r"C:\Windows\System32\taskkill.exe"


def popen_kwargs() -> dict:
    """Return OS-appropriate process-group creation kwargs for subprocess.Popen."""
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)}
    return {"start_new_session": True}


def stop_process_tree(proc: subprocess.Popen, wait_sec: float = 2.0) -> None:
    """Terminate a process and all its descendants reliably on Windows and POSIX."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        with contextlib.suppress(Exception):
            subprocess.run(
                [_win_taskkill(), "/F", "/T", "/PID", str(proc.pid)],
                cwd=tempfile.gettempdir(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
        if proc.poll() is None:
            with contextlib.suppress(Exception):
                proc.kill()
        with contextlib.suppress(Exception):
            proc.wait(timeout=wait_sec)
        return

    # POSIX process-group kill
    for sig in (signal.SIGTERM, signal.SIGKILL):
        if proc.poll() is not None:
            break
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            break
        except Exception:
            with contextlib.suppress(Exception):
                proc.kill()
        try:
            proc.wait(timeout=wait_sec if sig == signal.SIGTERM else 2.0)
        except subprocess.TimeoutExpired:
            continue


class BoundedSubprocessError(RuntimeError):
    def __init__(self, kind: str, message: str):
        self.kind = kind  # timeout | output_limit | unavailable
        super().__init__(message)


def run_bounded(
    cmd: list[str],
    *,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    timeout: float = 30.0,
    max_stdout: int = 2 * 1024 * 1024,
    max_stderr: int = 512 * 1024,
    max_total: int = 2 * 1024 * 1024,
    poll_cb: Callable[[], None] | None = None,
) -> tuple[int, bytes, bytes]:
    """Run `cmd` without a shell, draining pipes on daemon threads within time/size caps."""
    deadline = time.monotonic() + max(0.05, float(timeout))
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd or (tempfile.gettempdir() if os.name == "nt" else None),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            **popen_kwargs(),
        )
    except OSError as exc:
        raise BoundedSubprocessError("unavailable", f"Failed to start {cmd[0]}: {exc}") from exc

    bufs = {"stdout": bytearray(), "stderr": bytearray()}
    limits = {"stdout": max_stdout, "stderr": max_stderr}
    lock = threading.Lock()
    overflow = threading.Event()
    overflow_msg: list[str] = []

    def _drain(stream, key: str) -> None:
        try:
            while not overflow.is_set():
                chunk = stream.read(65536)
                if not chunk:
                    break
                with lock:
                    bufs[key].extend(chunk)
                    total = len(bufs["stdout"]) + len(bufs["stderr"])
                    if len(bufs[key]) > limits[key] or total > max_total:
                        overflow_msg.append(f"Process {key}/total output exceeded byte budget")
                        overflow.set()
                        break
        except Exception:
            _ignored = None  # intentional best-effort fallback
        finally:
            with contextlib.suppress(Exception):
                stream.close()

    t_out = threading.Thread(target=_drain, args=(proc.stdout, "stdout"), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, "stderr"), daemon=True)
    proc_done = threading.Event()

    def _wait_proc() -> None:
        with contextlib.suppress(Exception):
            proc.wait()
        proc_done.set()

    t_wait = threading.Thread(target=_wait_proc, daemon=True)
    t_out.start()
    t_err.start()
    t_wait.start()

    try:
        while True:
            if overflow.is_set():
                stop_process_tree(proc)
                raise BoundedSubprocessError("output_limit", overflow_msg[0] if overflow_msg else "Output limit exceeded")
            if poll_cb is not None:
                poll_cb()
            if proc_done.is_set() or proc.poll() is not None:
                break
            rem = deadline - time.monotonic()
            if rem <= 0:
                stop_process_tree(proc)
                raise BoundedSubprocessError("timeout", f"Process timed out after {timeout:.1f}s")
            wait_step = min(rem, 0.05 if poll_cb is not None else min(rem, 0.25))
            if proc_done.wait(timeout=wait_step):
                break

        left = max(0.2, deadline - time.monotonic())
        t_out.join(timeout=left)
        t_err.join(timeout=left)
        t_wait.join(timeout=0.2)
        if overflow.is_set():
            raise BoundedSubprocessError("output_limit", overflow_msg[0] if overflow_msg else "Output limit exceeded")
        return int(proc.returncode or 0), bytes(bufs["stdout"]), bytes(bufs["stderr"])
    except BaseException:
        stop_process_tree(proc)
        t_out.join(timeout=0.5)
        t_err.join(timeout=0.5)
        t_wait.join(timeout=0.2)
        raise
