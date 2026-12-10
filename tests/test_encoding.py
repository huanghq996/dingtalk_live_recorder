"""共享编码器选择测试：探测三态与编码参数。"""

from __future__ import annotations

import subprocess

import pytest

from dingtalk_live_recorder import encoding


def _completed(returncode: int, stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=["ffmpeg"], returncode=returncode, stderr=stderr)


def test_probe_reports_success_when_ffmpeg_exits_zero(monkeypatch) -> None:
    monkeypatch.setattr(encoding.subprocess, "run", lambda *a, **k: _completed(0))

    assert encoding.probe_nvidia_video_encoder("ffmpeg") is None


def test_probe_returns_stderr_when_ffmpeg_fails(monkeypatch) -> None:
    monkeypatch.setattr(
        encoding.subprocess,
        "run",
        lambda *a, **k: _completed(1, "Cannot load libnvidia-encode.so\nNo device"),
    )

    assert (
        encoding.probe_nvidia_video_encoder("ffmpeg")
        == "Cannot load libnvidia-encode.so | No device"
    )


def test_probe_returns_oserror_text_when_ffmpeg_missing(monkeypatch) -> None:
    def failing_run(*args, **kwargs):
        raise OSError("ffmpeg not found")

    monkeypatch.setattr(encoding.subprocess, "run", failing_run)

    assert encoding.probe_nvidia_video_encoder("ffmpeg") == "ffmpeg not found"


def test_probe_reports_timeout(monkeypatch) -> None:
    def timing_out_run(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="ffmpeg", timeout=1)

    monkeypatch.setattr(encoding.subprocess, "run", timing_out_run)

    assert "超过" in encoding.probe_nvidia_video_encoder("ffmpeg")


def test_auto_encoder_uses_nvenc_after_successful_probe(monkeypatch) -> None:
    monkeypatch.setattr(encoding, "probe_nvidia_video_encoder", lambda _: None)

    assert encoding.select_video_codec("ffmpeg", "auto") == encoding.NVIDIA_VIDEO_CODEC


def test_auto_encoder_falls_back_to_software_when_probe_fails(monkeypatch) -> None:
    monkeypatch.setattr(
        encoding,
        "probe_nvidia_video_encoder",
        lambda _: "NVENC driver is unavailable",
    )

    assert encoding.select_video_codec("ffmpeg", "auto") == encoding.SOFTWARE_VIDEO_CODEC


def test_explicit_nvenc_fails_when_probe_fails(monkeypatch) -> None:
    monkeypatch.setattr(
        encoding,
        "probe_nvidia_video_encoder",
        lambda _: "NVENC driver is unavailable",
    )

    with pytest.raises(RuntimeError, match="NVENC driver is unavailable"):
        encoding.select_video_codec("ffmpeg", "h264_nvenc")


def test_explicit_software_encoder_skips_probe(monkeypatch) -> None:
    def unexpected_probe(_: str) -> str | None:
        raise AssertionError("显式选择 libx264 时不应探测 NVENC")

    monkeypatch.setattr(encoding, "probe_nvidia_video_encoder", unexpected_probe)

    assert encoding.select_video_codec("ffmpeg", "libx264") == encoding.SOFTWARE_VIDEO_CODEC


def test_unknown_encoder_is_rejected() -> None:
    with pytest.raises(ValueError):
        encoding.select_video_codec("ffmpeg", "h265")


def test_video_codec_arguments_use_encoder_specific_quality_controls() -> None:
    assert encoding.video_codec_args("libx264") == ["-preset", "fast", "-crf", "24"]
    assert encoding.video_codec_args("h264_nvenc") == [
        "-preset",
        "p5",
        "-tune",
        "hq",
        "-rc",
        "vbr",
        "-cq",
        "24",
        "-b:v",
        "0",
    ]
    with pytest.raises(ValueError):
        encoding.video_codec_args("h265")
