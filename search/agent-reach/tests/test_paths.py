# -*- coding: utf-8 -*-
"""Behavior tests for cross-platform path and remediation helpers."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from agent_reach.utils import paths


def _find_posix_sh():
    shell = shutil.which("sh")
    if shell:
        return shell
    git = shutil.which("git")
    if git:
        git_root = Path(git).resolve().parent.parent
        for rel in (("usr", "bin", "sh.exe"), ("bin", "sh.exe")):
            cand = git_root.joinpath(*rel)
            if cand.is_file():
                return str(cand)
    return None


def test_posix_ytdlp_fix_is_single_line_executable_and_idempotent(
    monkeypatch, tmp_path
):
    shell = _find_posix_sh()
    if not shell:
        pytest.skip("POSIX sh is unavailable on this platform")
    run_env = os.environ.copy()
    shell_dir = str(Path(shell).resolve().parent)
    run_env["PATH"] = shell_dir + os.pathsep + run_env.get("PATH", "")
    monkeypatch.setattr(paths.sys, "platform", "linux")
    monkeypatch.setattr(paths.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)

    command = paths.render_ytdlp_fix_command()

    assert "\n" not in command
    subprocess.run([shell, "-c", command], check=True, env=run_env)
    subprocess.run([shell, "-c", command], check=True, env=run_env)

    config = tmp_path / ".config" / "yt-dlp" / "config"
    assert config.read_text(encoding="utf-8") == "--js-runtimes node\n"


def test_ytdlp_config_dir_matches_upstream_first_user_location(
    monkeypatch, tmp_path
):
    from yt_dlp.options import get_user_config_dirs

    config_home = tmp_path / "xdg-config"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))

    expected = Path(next(get_user_config_dirs("yt-dlp")))

    assert paths.get_ytdlp_config_dir() == expected
