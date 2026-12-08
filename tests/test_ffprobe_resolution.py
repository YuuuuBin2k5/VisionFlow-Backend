"""Validate tool selection against broken launchers and explicit configuration."""
import os
import subprocess
from types import SimpleNamespace

import pytest

from worker.config import render_profile as profile


@pytest.fixture(autouse=True)
def isolated_tools(monkeypatch, tmp_path):
    import imageio_ffmpeg
    profile._ffprobe_works.cache_clear()
    monkeypatch.delenv("VISIONFLOW_FFPROBE_PATH", raising=False)
    monkeypatch.setattr(profile, "__file__", str(tmp_path / "workspace/backend/worker/config/render_profile.py"))
    monkeypatch.setattr(imageio_ffmpeg, "get_ffmpeg_exe", lambda: str(tmp_path / "imageio/ffmpeg.exe"))
    monkeypatch.setattr(os, "get_exec_path", lambda: [])
    yield
    profile._ffprobe_works.cache_clear()


def binary(tmp_path, name="ffprobe.exe"):
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"fake executable for mocked subprocess")
    return path


def test_explicit_path_with_spaces_is_validated(monkeypatch, tmp_path):
    path = binary(tmp_path, "tools with spaces/ffprobe.exe")
    monkeypatch.setenv("VISIONFLOW_FFPROBE_PATH", f'"{path}"')
    calls = []
    def run(args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(returncode=0, stdout="ffprobe version test\n")
    monkeypatch.setattr(subprocess, "run", run)
    assert profile.resolve_ffprobe_exe().strip('"') == str(path.resolve())
    assert calls[0][0] == [str(path.resolve()), "-version"]
    assert calls[0][1]["timeout"] == 3


@pytest.mark.parametrize("outcome", ["wrong_program", "failed", "timeout"])
def test_invalid_override_never_falls_back(monkeypatch, tmp_path, outcome):
    path = binary(tmp_path)
    monkeypatch.setenv("VISIONFLOW_FFPROBE_PATH", str(path))
    def run(*args, **kwargs):
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(args[0], 3)
        return SimpleNamespace(returncode=1 if outcome == "failed" else 0, stdout="unrelated program")
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(RuntimeError, match="VISIONFLOW_FFPROBE_PATH"):
        profile.resolve_ffprobe_exe()


def test_skip_broken_first_path_entry(monkeypatch, tmp_path):
    broken = binary(tmp_path, "bad/ffprobe.exe")
    good = binary(tmp_path, "good/ffprobe.exe")
    monkeypatch.setattr(os, "get_exec_path", lambda: [str(broken.parent), str(good.parent)])
    monkeypatch.setattr(profile.shutil, "which", lambda name, path: str(broken if path == str(broken.parent) else good))
    monkeypatch.setattr(subprocess, "run", lambda args, **kwargs: SimpleNamespace(
        returncode=1 if args[0] == str(broken.resolve()) else 0,
        stdout="ffprobe version test",
    ))
    assert profile.resolve_ffprobe_exe().strip('"') == str(good.resolve())


def test_missing_tool_has_actionable_error():
    with pytest.raises(RuntimeError, match="FFPROBE_UNAVAILABLE"):
        profile.resolve_ffprobe_exe()


def test_replacement_binary_is_revalidated(monkeypatch, tmp_path):
    path = binary(tmp_path)
    monkeypatch.setenv("VISIONFLOW_FFPROBE_PATH", str(path))
    calls = []
    def run(*args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout="ffprobe version test")
    monkeypatch.setattr(subprocess, "run", run)
    profile.resolve_ffprobe_exe()
    profile.resolve_ffprobe_exe()
    assert len(calls) == 1
    path.write_bytes(b"replacement, different size")
    profile.resolve_ffprobe_exe()
    assert len(calls) == 2
