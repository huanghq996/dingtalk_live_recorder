"""Linux 录制管线测试：参数构造、停止/校验/异常路径用假进程，mux 用 lavfi 合成输入。

不触碰真实钉钉窗口、不采集用户屏幕与声卡：所有窗口调用都被替换为假实现，
集成测试把 x11grab/pulse 输入换成 ffmpeg 的 lavfi 合成源。
"""

from __future__ import annotations

import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

if sys.platform != "linux":
    pytest.skip("Linux 录制管线测试，非 linux 平台跳过", allow_module_level=True)

from dingtalk_live_recorder.linux import ocr as linux_ocr
from dingtalk_live_recorder.linux import recorder, x11

WINDOW_ID = 0x80001D
WINDOW = x11.WindowInfo(
    window_id=WINDOW_ID,
    title="直播",
    x=100,
    y=100,
    width=1360,
    height=960,
    mapped=True,
)
GEOMETRY = (1360, 960)


class FakeProcess:
    def __init__(self, command: list[str], *, stall_wait: bool = False) -> None:
        self.command = command
        self.returncode: int | None = None
        self.signals: list[int] = []
        self.terminate_calls = 0
        self.kill_calls = 0
        self.wait_timeouts: list[float | None] = []
        self._stall_wait = stall_wait
        self._wait_calls = 0

    def poll(self) -> int | None:
        return self.returncode

    def send_signal(self, sig: int) -> None:
        self.signals.append(sig)
        self.returncode = 255

    def wait(self, timeout: float | None = None) -> int | None:
        self.wait_timeouts.append(timeout)
        self._wait_calls += 1
        if self._stall_wait and self._wait_calls <= 2:
            raise subprocess.TimeoutExpired(cmd="ffmpeg", timeout=timeout)
        return self.returncode

    def terminate(self) -> None:
        self.terminate_calls += 1
        self.returncode = -signal.SIGTERM

    def kill(self) -> None:
        self.kill_calls += 1
        self.returncode = -signal.SIGKILL


@pytest.fixture
def window_stub(monkeypatch) -> dict:
    """把窗口层换成可控假实现，并加速轮询。"""
    state = {"exists": True, "geometry": GEOMETRY, "captures": 0}

    def window_exists(_: int) -> bool:
        return state["exists"]

    def window_geometry(_: int) -> tuple[int, int] | None:
        geometry = state["geometry"]
        if isinstance(geometry, list):
            return geometry.pop(0) if len(geometry) > 1 else geometry[0]
        return geometry

    def capture(_: x11.WindowInfo):
        state["captures"] += 1
        import numpy as np

        return np.zeros((960, 1360, 3), dtype=np.uint8)

    monkeypatch.setattr(recorder.x11, "get_display", lambda: ":0")
    monkeypatch.setattr(recorder.x11, "window_exists", window_exists)
    monkeypatch.setattr(recorder.x11, "window_geometry", window_geometry)
    monkeypatch.setattr(recorder.x11, "capture", capture)
    monkeypatch.setattr(recorder, "POLL_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(recorder, "OCR_INTERVAL_SECONDS", 3600.0)
    monkeypatch.setattr(recorder, "open_end_detector", lambda: None)
    return state


@pytest.fixture
def fake_popen(monkeypatch) -> list[FakeProcess]:
    created: list[FakeProcess] = []

    def factory(command: list[str], **kwargs) -> FakeProcess:
        process = FakeProcess(command)
        Path(command[-1]).write_bytes(b"fake mkv")
        created.append(process)
        return process

    monkeypatch.setattr(recorder.subprocess, "Popen", factory)
    return created


@pytest.fixture
def verified(monkeypatch) -> list[Path]:
    probed: list[Path] = []

    def fake_probe(_: str, path: Path) -> dict:
        probed.append(path)
        return {"format": {"duration": "1.0", "size": "1024"}}

    monkeypatch.setattr(recorder, "probe_recording", fake_probe)
    monkeypatch.setattr(recorder, "probe_audio_mean_volume", lambda *_: -20.0)
    return probed


def _make_recorder(
    tmp_path: Path, audio_source: str = "auto_null.monitor"
) -> recorder.LinuxLiveRecorder:
    return recorder.LinuxLiveRecorder(
        tmp_path,
        video_encoder="libx264",
        audio_source=audio_source,
    )


def test_record_command_uses_x11grab_pulse_and_part_output(tmp_path: Path) -> None:
    output = tmp_path / "群_20261210_120000.part.mkv"
    command = recorder.build_record_command(
        "ffmpeg",
        WINDOW_ID,
        ":0",
        "auto_null.monitor",
        output,
        "libx264",
    )

    display_index = command.index(":0")
    assert command[display_index - 7 : display_index + 1] == [
        "-f",
        "x11grab",
        "-window_id",
        "0x80001d",
        "-framerate",
        "30",
        "-i",
        ":0",
    ]
    audio_index = command.index("auto_null.monitor")
    assert command[audio_index - 3 : audio_index + 1] == [
        "-f",
        "pulse",
        "-i",
        "auto_null.monitor",
    ]
    assert command[command.index("-vf") + 1] == recorder.VIDEO_FILTER
    assert "scale=1280:720" in recorder.VIDEO_FILTER
    assert command[command.index("-af") + 1] == recorder.AUDIO_FILTER
    assert "loudnorm=I=-16:TP=-1.5:LRA=11" in recorder.AUDIO_FILTER
    assert command[command.index("-c:v") + 1] == "libx264"
    assert command[command.index("-c:a") + 1] == "aac"
    assert command[command.index("-b:a") + 1] == "128k"
    assert command[command.index("-ar") + 1] == "48000"
    assert command[-1] == str(output)
    assert command[-1].endswith(".part.mkv")


def test_record_command_matches_existing_h264_quality_controls(tmp_path: Path) -> None:
    command = recorder.build_record_command(
        "ffmpeg", WINDOW_ID, ":0", "auto_null.monitor", tmp_path / "x.part.mkv", "libx264"
    )

    for flag, value in (
        ("-profile:v", "high"),
        ("-pix_fmt", "yuv420p"),
        ("-g", "60"),
        ("-preset", "fast"),
        ("-crf", "24"),
    ):
        assert command[command.index(flag) + 1] == value


def test_sigint_stop_verifies_and_drops_part_suffix(
    tmp_path: Path, window_stub, fake_popen, verified
) -> None:
    live_recorder = _make_recorder(tmp_path)

    result = live_recorder.record(WINDOW, "公司群", stop=lambda: True)

    assert len(fake_popen) == 1
    process = fake_popen[0]
    assert process.signals == [signal.SIGINT]
    assert process.wait_timeouts == [recorder.FFMPEG_STOP_TIMEOUT_SECONDS]
    assert verified == [tmp_path / f"{result.stem.split('.')[0]}.part.mkv"]
    assert result.suffix == ".mkv"
    assert ".part" not in result.name
    assert result.exists()
    assert not result.with_name(f"{result.stem}.part.mkv").exists()
    assert not list(tmp_path.glob("*.ffmpeg.log"))


def test_output_stem_sets_replay_filename_and_sanitizes(
    tmp_path: Path, window_stub, fake_popen, verified
) -> None:
    live_recorder = _make_recorder(tmp_path)

    result = live_recorder.record(
        WINDOW,
        "公司群",
        stop=lambda: True,
        output_stem="群A_回放_第一集/非法",
    )

    assert result.name.startswith("群A_回放_第一集_非法_")
    assert result.suffix == ".mkv"
    assert not list(tmp_path.glob("*.part.mkv*"))


def test_verification_failure_keeps_part_file(
    tmp_path: Path, window_stub, fake_popen, monkeypatch
) -> None:
    def failing_probe(_: str, path: Path) -> dict:
        raise RuntimeError("录制文件帧率异常: 25/1")

    monkeypatch.setattr(recorder, "probe_recording", failing_probe)
    live_recorder = _make_recorder(tmp_path)

    with pytest.raises(recorder.RecordingVerificationError, match="帧率异常"):
        live_recorder.record(WINDOW, "公司群", stop=lambda: True)

    part_files = list(tmp_path.glob("*.part.mkv"))
    assert len(part_files) == 1
    assert not [path for path in tmp_path.glob("*.mkv") if ".part.mkv" not in path.name]


def test_window_disappearing_stops_and_finalizes(
    tmp_path: Path, window_stub, fake_popen, verified
) -> None:
    window_stub["exists"] = False
    live_recorder = _make_recorder(tmp_path)

    result = live_recorder.record(WINDOW, "公司群")

    assert fake_popen[0].signals == [signal.SIGINT]
    assert result.exists()
    assert ".part" not in result.name


def test_window_resize_raises_and_keeps_part_file(
    tmp_path: Path, window_stub, fake_popen, verified
) -> None:
    window_stub["geometry"] = [GEOMETRY, GEOMETRY, (1000, 700)]
    live_recorder = _make_recorder(tmp_path)

    with pytest.raises(recorder.WindowResizedError, match="1360x960 -> 1000x700"):
        live_recorder.record(WINDOW, "公司群")

    process = fake_popen[0]
    assert process.signals == [signal.SIGINT]
    assert process.wait_timeouts == [recorder.FFMPEG_STOP_TIMEOUT_SECONDS]
    assert len(list(tmp_path.glob("*.part.mkv"))) == 1
    assert not list(tmp_path.glob("群_*.mkv"))


def test_ocr_end_marker_stops_recording(
    tmp_path: Path, window_stub, fake_popen, verified, monkeypatch
) -> None:
    from dingtalk_live_recorder.linux.ocr import OcrItem

    class FakeDetector:
        def __init__(self) -> None:
            self.calls = 0
            self.closed = False

        def recognize(self, image, roi, expected) -> list[OcrItem]:
            self.calls += 1
            return [OcrItem("直播已结束", (100, 100, 200, 40))]

        def close(self) -> None:
            self.closed = True

    detector = FakeDetector()
    monkeypatch.setattr(recorder, "OCR_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(recorder, "open_end_detector", lambda: detector)
    live_recorder = _make_recorder(tmp_path)

    result = live_recorder.record(WINDOW, "公司群")

    assert detector.calls >= 1
    assert detector.closed
    assert result.exists()


def test_ocr_end_detector_failure_degrades_to_window_detection(monkeypatch, caplog) -> None:
    def failing_ocr(*args, **kwargs):
        raise RuntimeError("模型缺失")

    monkeypatch.setattr(linux_ocr, "LinuxOcr", failing_ocr)

    with caplog.at_level("WARNING"):
        assert recorder.open_end_detector() is None
    assert "降级为仅窗口检测" in caplog.text


def test_auto_audio_source_failure_lists_candidates(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        recorder,
        "audio_source_candidates",
        lambda: ["auto_null.monitor", "speaker.monitor"],
    )
    monkeypatch.setattr(recorder, "probe_audio_source", lambda *_: False)

    def unexpected_popen(*args, **kwargs):
        raise AssertionError("没有可用音源时不应启动 ffmpeg")

    monkeypatch.setattr(recorder.subprocess, "Popen", unexpected_popen)
    live_recorder = _make_recorder(tmp_path, audio_source="auto")

    with pytest.raises(recorder.AudioSourceError) as error:
        live_recorder.record(WINDOW, "公司群", stop=lambda: True)
    message = str(error.value)
    assert "auto_null.monitor" in message
    assert "speaker.monitor" in message


def test_auto_audio_candidates_try_auto_null_before_default_sink(monkeypatch) -> None:
    monkeypatch.setattr(recorder, "default_sink_monitor", lambda: "speaker.monitor")

    assert recorder.audio_source_candidates() == ["auto_null.monitor", "speaker.monitor"]


def test_auto_audio_candidates_deduplicate_default_sink(monkeypatch) -> None:
    monkeypatch.setattr(recorder, "default_sink_monitor", lambda: "auto_null.monitor")

    assert recorder.audio_source_candidates() == ["auto_null.monitor"]


def test_auto_audio_candidates_skip_missing_default_sink(monkeypatch) -> None:
    monkeypatch.setattr(recorder, "default_sink_monitor", lambda: None)

    assert recorder.audio_source_candidates() == ["auto_null.monitor"]


def test_explicit_audio_source_is_not_probed(
    tmp_path: Path, window_stub, fake_popen, verified, monkeypatch
) -> None:
    def unexpected_probe(*_: object) -> bool:
        raise AssertionError("显式配置音源时不应探测其他音源")

    monkeypatch.setattr(recorder, "probe_audio_source", unexpected_probe)
    live_recorder = _make_recorder(tmp_path, audio_source="my_sink.monitor")

    result = live_recorder.record(WINDOW, "公司群", stop=lambda: True)

    command = fake_popen[0].command
    audio_index = command.index("my_sink.monitor")
    assert command[audio_index - 3 : audio_index + 1] == [
        "-f",
        "pulse",
        "-i",
        "my_sink.monitor",
    ]
    assert result.exists()


def test_ctrl_c_finalizes_file_then_propagates_interrupt(
    tmp_path: Path, window_stub, fake_popen, verified
) -> None:
    def stopped_by_ctrl_c() -> bool:
        raise KeyboardInterrupt

    live_recorder = _make_recorder(tmp_path)

    with pytest.raises(KeyboardInterrupt):
        live_recorder.record(WINDOW, "公司群", stop=stopped_by_ctrl_c)

    process = fake_popen[0]
    assert process.signals == [signal.SIGINT]
    assert process.wait_timeouts == [recorder.FFMPEG_STOP_TIMEOUT_SECONDS]
    finals = [path for path in tmp_path.glob("*.mkv") if ".part.mkv" not in path.name]
    assert len(finals) == 1
    assert not list(tmp_path.glob("*.part.mkv"))
    assert not list(tmp_path.glob("*.ffmpeg.log"))


def test_ctrl_c_with_verification_failure_keeps_evidence_and_propagates(
    tmp_path: Path, window_stub, fake_popen, monkeypatch, caplog
) -> None:
    def failing_probe(_: str, path: Path) -> dict:
        raise RuntimeError("帧率异常: 25/1")

    def stopped_by_ctrl_c() -> bool:
        raise KeyboardInterrupt

    monkeypatch.setattr(recorder, "probe_recording", failing_probe)
    live_recorder = _make_recorder(tmp_path)

    with caplog.at_level("ERROR"):
        with pytest.raises(KeyboardInterrupt):
            live_recorder.record(WINDOW, "公司群", stop=stopped_by_ctrl_c)

    process = fake_popen[0]
    assert process.signals == [signal.SIGINT]
    assert len(list(tmp_path.glob("*.part.mkv"))) == 1
    assert len(list(tmp_path.glob("*.part.mkv.ffmpeg.log"))) == 1
    assert not [path for path in tmp_path.glob("*.mkv") if ".part.mkv" not in path.name]
    assert "录制校验失败" in caplog.text


def test_unexpected_error_still_stops_ffmpeg(tmp_path: Path, window_stub, fake_popen) -> None:
    def failing_stop() -> bool:
        raise RuntimeError("会话层异常")

    live_recorder = _make_recorder(tmp_path)

    with pytest.raises(RuntimeError, match="会话层异常"):
        live_recorder.record(WINDOW, "公司群", stop=failing_stop)

    process = fake_popen[0]
    assert process.signals == [signal.SIGINT]
    assert process.wait_timeouts == [recorder.FFMPEG_STOP_TIMEOUT_SECONDS]


def test_close_terminates_and_kills_stuck_ffmpeg(tmp_path: Path) -> None:
    live_recorder = _make_recorder(tmp_path)
    process = FakeProcess(["ffmpeg"], stall_wait=True)
    live_recorder._active_process = process  # type: ignore[assignment]

    live_recorder.close()

    assert process.signals == [signal.SIGINT]
    assert process.terminate_calls == 1
    assert process.kill_calls == 1
    assert process.wait_timeouts == [
        recorder.FFMPEG_STOP_TIMEOUT_SECONDS,
        recorder.FFMPEG_TERMINATE_TIMEOUT_SECONDS,
        None,
    ]
    assert live_recorder._active_process is None


LAVFI_VIDEO_INPUT = ["-f", "lavfi", "-i", "testsrc=size=640x360:rate=30"]
LAVFI_AUDIO_INPUT = ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000"]


class LavfiRecorder(recorder.LinuxLiveRecorder):
    """把 x11grab/pulse 输入换成 lavfi 合成源，其余编码参数保持生产值。"""

    def _build_command(self, window, display, audio_source, part_path):
        return recorder.build_record_command(
            self._ffmpeg,
            window.window_id,
            display,
            audio_source,
            part_path,
            self._video_codec,
            video_input=LAVFI_VIDEO_INPUT,
            audio_input=LAVFI_AUDIO_INPUT,
        )


def test_lavfi_recording_produces_verified_mkv(tmp_path: Path, window_stub) -> None:
    if not (recorder.shutil.which("ffmpeg") and recorder.shutil.which("ffprobe")):
        pytest.skip("本机没有 ffmpeg/ffprobe")

    live_recorder = LavfiRecorder(tmp_path, video_encoder="libx264", audio_source="unused")
    deadline = time.monotonic() + 2.5

    result = live_recorder.record(WINDOW, "合成测试", stop=lambda: time.monotonic() >= deadline)

    assert result.exists()
    assert ".part" not in result.name
    assert not list(tmp_path.glob("*.part.mkv"))
    detail = recorder.probe_recording(live_recorder._ffprobe, result)
    video = next(s for s in detail["streams"] if s["codec_type"] == "video")
    audio = next(s for s in detail["streams"] if s["codec_type"] == "audio")
    assert video["codec_name"] == "h264"
    assert (video["width"], video["height"]) == (1280, 720)
    assert video["r_frame_rate"] == "30/1"
    assert audio["codec_name"] == "aac"
    mean_volume = recorder.probe_audio_mean_volume(live_recorder._ffmpeg, result)
    assert mean_volume is not None
    assert mean_volume > recorder.AUDIO_SILENCE_MEAN_VOLUME_DB


class SilentLavfiRecorder(LavfiRecorder):
    """同上，但音频源换成 ``anullsrc``，用来复现录制期音频通路丢失。"""

    def _build_command(self, window, display, audio_source, part_path):
        return recorder.build_record_command(
            self._ffmpeg,
            window.window_id,
            display,
            audio_source,
            part_path,
            self._video_codec,
            video_input=LAVFI_VIDEO_INPUT,
            audio_input=["-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono"],
        )


def test_silent_audio_recording_is_flagged_and_file_kept(
    tmp_path: Path, window_stub
) -> None:
    if not (recorder.shutil.which("ffmpeg") and recorder.shutil.which("ffprobe")):
        pytest.skip("本机没有 ffmpeg/ffprobe")

    live_recorder = SilentLavfiRecorder(
        tmp_path, video_encoder="libx264", audio_source="unused"
    )
    deadline = time.monotonic() + 1.5

    with pytest.raises(recorder.RecordingAudioSilentError, match="音频静音"):
        live_recorder.record(
            WINDOW, "合成静音", stop=lambda: time.monotonic() >= deadline
        )

    finals = [path for path in tmp_path.glob("*.mkv") if ".part.mkv" not in path.name]
    assert len(finals) == 1
    assert finals[0].stat().st_size > 0
    assert not list(tmp_path.glob("*.part.mkv"))


def test_audio_volume_probe_returns_none_without_statistic(
    tmp_path: Path, monkeypatch, caplog: pytest.LogCaptureFixture
) -> None:
    class FakeResult:
        returncode = 0
        stdout = ""
        stderr = "[Parsed_volumedetect_0 @ 0x0] max_volume: -3.0 dB"

    monkeypatch.setattr(
        recorder.subprocess, "run", lambda *args, **kwargs: FakeResult()
    )

    assert recorder.probe_audio_mean_volume("ffmpeg", tmp_path / "x.mkv") is None
    assert "未返回音频音量统计" in caplog.text


def test_unreadable_audio_volume_warns_and_keeps_recording(
    tmp_path: Path, window_stub, fake_popen, verified, monkeypatch, caplog
) -> None:
    monkeypatch.setattr(recorder, "probe_audio_mean_volume", lambda *_: None)
    live_recorder = _make_recorder(tmp_path)

    with caplog.at_level("WARNING"):
        result = live_recorder.record(WINDOW, "公司群", stop=lambda: True)

    assert result.exists()
    assert ".part" not in result.name
    assert "无法读取录制音频音量，跳过音频静音校验" in caplog.text
