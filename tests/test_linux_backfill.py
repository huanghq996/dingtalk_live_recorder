"""回放补录测试：假 X11/OCR/录制器，覆盖去重、失败续跑、导航与结束判定。"""

from __future__ import annotations

import logging
import re
from pathlib import Path

import numpy as np
import pytest

from dingtalk_live_recorder.config import ReplayConfig
from dingtalk_live_recorder.linux import app as linux_app
from dingtalk_live_recorder.linux import x11
from dingtalk_live_recorder.linux.backfill import (
    MP4_EXPECTED,
    PROGRESS_EXPECTED,
    BackfillPageError,
    PlaybackEndDetector,
    ReplayBackfill,
)
from dingtalk_live_recorder.linux.ocr import OcrItem
from dingtalk_live_recorder.linux.state import BackfillState

MAIN_ID = 0x80001D
MAIN_TITLE = "钉钉"
GROUP = "目标群"
FOLDER = "回放文件夹"
ANCHOR = OcrItem("未读1", (10, 10, 40, 20))
GROUP_BOX = (20, 300, 80, 20)
TAB_BOX = (600, 60, 40, 20)
FOLDER_BOX = (600, 150, 120, 20)
FILE_X = 600
FILE_TOP = 220
FILE_HEIGHT = 40
FILE_WIDTH = 300


def blank_image() -> np.ndarray:
    return np.zeros((640, 1022, 3), dtype=np.uint8)


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class FakeUi:
    """同时实现 x11 模块与 OCR 接口的假界面。"""

    def __init__(
        self,
        files: list[str],
        *,
        group: str = GROUP,
        folder: str = "",
        page_size: int = 3,
    ) -> None:
        self.window = x11.WindowInfo(MAIN_ID, MAIN_TITLE, 0, 0, 1022, 640, True)
        self.files = list(files)
        self.page_size = page_size
        self.offset = 0
        self.group = group
        self.folder = folder
        self.group_present = True
        self.tab_present = True
        self.folder_present = True
        self.windows: dict[int, x11.WindowInfo] = {MAIN_ID: self.window}
        self.images: dict[int, np.ndarray] = {MAIN_ID: blank_image()}
        self.clicks: list[tuple[int, int, int]] = []
        self.focuses: list[int] = []
        self.scrolls: list[tuple[int, int, tuple[int, int] | None]] = []
        self.closed: list[int] = []
        self.opened: list[int] = []
        self._next_window_id = 0x900000

    # -- X11 接口 -----------------------------------------------------------

    def list_dingtalk_windows(self) -> list[x11.WindowInfo]:
        return list(self.windows.values())

    def capture(self, window: x11.WindowInfo) -> np.ndarray:
        return self.images[window.window_id]

    def click(self, window: x11.WindowInfo, x: int, y: int) -> None:
        self.clicks.append((window.window_id, x, y))
        if window.window_id != MAIN_ID:
            return
        name = self._file_at(x, y)
        if name is not None:
            self._open_playback(name)

    def focus(self, window: x11.WindowInfo) -> None:
        self.focuses.append(window.window_id)

    def scroll(
        self,
        window: x11.WindowInfo,
        dx: int,
        dy: int,
        *,
        at: tuple[int, int] | None = None,
    ) -> None:
        self.scrolls.append((dx, dy, at))
        self.offset = min(self.offset + self.page_size, len(self.files))

    def close_window(self, window: x11.WindowInfo) -> bool:
        self.closed.append(window.window_id)
        self.windows.pop(window.window_id, None)
        self.images.pop(window.window_id, None)
        return True

    def window_exists(self, window_id: int) -> bool:
        return window_id in self.windows

    # -- OCR 接口 -----------------------------------------------------------

    def recognize(
        self,
        image: np.ndarray,
        roi: tuple[int, int, int, int],
        expected: list[str],
    ) -> list[OcrItem]:
        if not expected:
            return [ANCHOR]
        if expected == [MP4_EXPECTED]:
            return [
                OcrItem(
                    name,
                    (FILE_X, FILE_TOP + index * FILE_HEIGHT, FILE_WIDTH, 20),
                )
                for index, name in enumerate(self._visible())
            ]
        if expected == [re.escape("文件")]:
            return [OcrItem("文件", TAB_BOX)] if self.tab_present else []
        if expected == [PROGRESS_EXPECTED]:
            return []
        if self.folder and expected == [re.escape(self.folder)]:
            return [OcrItem(self.folder, FOLDER_BOX)] if self.folder_present else []
        if expected == [re.escape(self.group)]:
            return [OcrItem(self.group, GROUP_BOX)] if self.group_present else []
        return []

    # -- 辅助 ---------------------------------------------------------------

    def _visible(self) -> list[str]:
        return self.files[self.offset : self.offset + self.page_size]

    def _file_at(self, x: int, y: int) -> str | None:
        if x < 500 or y < FILE_TOP:
            return None
        index = (y - FILE_TOP) // FILE_HEIGHT
        visible = self._visible()
        return visible[index] if index < len(visible) else None

    def _open_playback(self, name: str) -> None:
        self._next_window_id += 1
        window = x11.WindowInfo(
            self._next_window_id,
            name,
            0,
            0,
            1360,
            960,
            True,
        )
        self.windows[window.window_id] = window
        self.images[window.window_id] = blank_image()
        self.opened.append(window.window_id)


class FakeSession:
    def __init__(self, ui: FakeUi) -> None:
        self.window = ui.window
        self.ocr = ui
        self.closed = 0

    def close(self) -> None:
        self.closed += 1


class FakeRecorder:
    def __init__(self, output_dir: Path, fail_stems: set[str] | None = None) -> None:
        self.output_dir = output_dir
        self.fail_stems = fail_stems or set()
        self.calls: list[tuple[int, str, str]] = []
        self.output_paths: list[Path] = []
        self.parts_at_call: list[list[str]] = []

    def record(
        self,
        window: x11.WindowInfo,
        group_name: str,
        *,
        stop=None,
        output_stem: str | None = None,
        output_path: Path | None = None,
    ) -> Path:
        stem = output_stem or group_name
        self.parts_at_call.append(
            [path.name for path in self.output_dir.glob("*.part.mkv")]
        )
        self.calls.append((window.window_id, group_name, stem))
        file_stem = stem.split("_回放_", 1)[-1]
        if file_stem in self.fail_stems:
            raise RuntimeError("ffmpeg 失败")
        path = (
            Path(output_path)
            if output_path is not None
            else self.output_dir / f"{stem}_20260101_000000.mkv"
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"video")
        self.output_paths.append(path)
        return path


def make_state(output_dir: Path) -> BackfillState:
    return BackfillState(output_dir, probe=lambda path: path.is_file())


def make_backfill(
    ui: FakeUi,
    tmp_path: Path,
    *,
    name_pattern: str = "",
    max_recordings: int = 0,
    recorder: FakeRecorder | None = None,
    state: BackfillState | None = None,
) -> tuple[ReplayBackfill, FakeRecorder, BackfillState]:
    output_dir = tmp_path / "recordings"
    output_dir.mkdir(parents=True, exist_ok=True)
    config = ReplayConfig(
        enabled=True,
        group=ui.group,
        folder=ui.folder,
        name_pattern=name_pattern,
        max_recordings_per_run=max_recordings,
        end_idle_seconds=10,
    )
    recorder = recorder or FakeRecorder(output_dir)
    state = state or make_state(output_dir)
    clock = FakeClock()
    backfill = ReplayBackfill(
        FakeSession(ui),
        recorder,
        state,
        config,
        output_dir,
        x11_module=ui,
        ocr=ui,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        playback_timeout=5.0,
        poll_interval=0.5,
    )
    return backfill, recorder, state


def test_records_only_pending_items_and_skips_done(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    ui = FakeUi([f"{GROUP}_第一集.mp4", "第二集.mp4", "第三集.mp4"])
    backfill, recorder, state = make_backfill(ui, tmp_path)
    done_output = tmp_path / "recordings" / "第二集_20251201_000000.mkv"
    done_output.write_bytes(b"video")
    state.mark(state.key(GROUP, "第二集.mp4"), "done", output=done_output)

    results = backfill.run()

    assert [item.status for item in results] == ["done", "skipped", "done"]
    assert len(recorder.calls) == 2
    assert recorder.calls[0][2] == f"{GROUP}_回放_{GROUP}_第一集"
    assert recorder.calls[1][2] == f"{GROUP}_回放_第三集"
    assert all(state.is_done(item_key) for item_key in state.entries())
    assert any("成功=2, 跳过=1, 失败=0" in record.getMessage() for record in caplog.records)


def test_name_pattern_limits_processed_files(tmp_path: Path) -> None:
    ui = FakeUi(["直播答疑-第一场.mp4", "直播答疑-第二场.mp4", "闲聊.mp4"], page_size=3)
    backfill, recorder, _state = make_backfill(ui, tmp_path, name_pattern="直播答疑")

    results = backfill.run()

    assert [item.file_name for item in results] == [
        "直播答疑-第一场.mp4",
        "直播答疑-第二场.mp4",
    ]
    assert len(recorder.calls) == 2


def test_second_run_skips_same_group_file_without_calling_recorder(
    tmp_path: Path,
) -> None:
    first_ui = FakeUi(["第一集.mp4"])
    first, first_recorder, _state = make_backfill(first_ui, tmp_path)
    first.run()
    assert len(first_recorder.calls) == 1

    second_ui = FakeUi(["第一集.mp4"])
    second_recorder = FakeRecorder(tmp_path / "recordings")
    second, _recorder, _state2 = make_backfill(
        second_ui,
        tmp_path,
        recorder=second_recorder,
    )
    results = second.run()

    assert [item.status for item in results] == ["skipped"]
    assert second_recorder.calls == []


def test_same_file_in_different_group_is_recorded_separately(
    tmp_path: Path,
) -> None:
    group_a = FakeUi(["同名.mp4"], group="群A")
    first, first_recorder, _state = make_backfill(group_a, tmp_path)
    first.run()

    group_b = FakeUi(["同名.mp4"], group="群B")
    second_recorder = FakeRecorder(tmp_path / "recordings")
    second, _recorder, _state2 = make_backfill(
        group_b,
        tmp_path,
        recorder=second_recorder,
    )
    second.run()

    assert len(first_recorder.calls) == 1
    assert len(second_recorder.calls) == 1
    assert second_recorder.calls[0][2] == "群B_回放_同名"


def test_recording_failure_marks_failed_and_continues(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    ui = FakeUi(["第一集.mp4", "第二集.mp4", "第三集.mp4"])
    backfill, recorder, state = make_backfill(ui, tmp_path, recorder=None)
    recorder.fail_stems.add("第二集")

    results = backfill.run()

    assert [item.status for item in results] == ["done", "failed", "done"]
    assert len(recorder.calls) == 3
    failed_entry = state.entry(state.key(GROUP, "第二集.mp4"))
    assert failed_entry["status"] == "failed"
    assert "ffmpeg 失败" in failed_entry["error"]
    assert state.status(state.key(GROUP, "第三集.mp4")) == "done"
    # 失败条目打开的播放窗口也会关闭。
    assert len(ui.opened) == 3
    assert sorted(ui.closed) == sorted(ui.opened)
    assert any("成功=2, 跳过=0, 失败=1" in record.getMessage() for record in caplog.records)


def test_ctrl_c_keeps_entry_recoverable_without_marking_done(
    tmp_path: Path,
) -> None:
    ui = FakeUi(["第一集.mp4", "第二集.mp4"])

    class InterruptingRecorder(FakeRecorder):
        def record(
            self,
            window: x11.WindowInfo,
            group_name: str,
            *,
            stop=None,
            output_stem: str | None = None,
            output_path: Path | None = None,
        ) -> Path:
            self.calls.append((window.window_id, group_name, output_stem or group_name))
            part = Path(output_path).with_suffix(".part.mkv")
            part.parent.mkdir(parents=True, exist_ok=True)
            part.write_bytes(b"partial")
            raise KeyboardInterrupt

    output_dir = tmp_path / "recordings"
    output_dir.mkdir(parents=True, exist_ok=True)
    recorder = InterruptingRecorder(output_dir)
    backfill, _recorder, state = make_backfill(ui, tmp_path, recorder=recorder)
    key = state.key(GROUP, "第一集.mp4")

    with pytest.raises(KeyboardInterrupt):
        backfill.run()

    entry = state.entry(key)
    assert entry["status"] == "recording"
    assert entry["error"] == ""
    assert entry["part"] and Path(entry["part"]).exists()
    assert state.status(state.key(GROUP, "第二集.mp4")) is None
    assert ui.opened and sorted(ui.closed) == sorted(ui.opened)

    recovered = make_state(output_dir)

    assert recovered.status(key) == "pending"
    assert not Path(entry["part"]).exists()


def test_state_records_exact_output_and_part_paths(tmp_path: Path) -> None:
    ui = FakeUi(["第一集.mp4"])
    backfill, recorder, state = make_backfill(ui, tmp_path)

    backfill.run()

    entry = state.entry(state.key(GROUP, "第一集.mp4"))
    assert entry["status"] == "done"
    assert len(recorder.output_paths) == 1
    assert entry["output"] == str(recorder.output_paths[0])
    assert entry["part"] == str(recorder.output_paths[0].with_suffix(".part.mkv"))


def test_missing_folder_raises_without_clicking_files_or_touching_state(
    tmp_path: Path,
) -> None:
    ui = FakeUi(["第一集.mp4"], folder=FOLDER)
    ui.folder_present = False
    backfill, recorder, state = make_backfill(ui, tmp_path)

    with pytest.raises(BackfillPageError, match="文件夹"):
        backfill.run()

    assert recorder.calls == []
    assert state.entries() == {}
    assert not [
        click for click in ui.clicks if click[1] >= FILE_X and click[2] >= FILE_TOP
    ]


def test_max_recordings_per_run_processes_only_first(tmp_path: Path) -> None:
    ui = FakeUi(["第一集.mp4", "第二集.mp4", "第三集.mp4"])
    backfill, recorder, _state = make_backfill(ui, tmp_path, max_recordings=1)

    results = backfill.run()

    assert len(results) == 1
    assert results[0].file_name == "第一集.mp4"
    assert len(recorder.calls) == 1


def test_scrolls_to_collect_files_beyond_first_page(tmp_path: Path) -> None:
    files = [f"第{index}集.mp4" for index in range(1, 6)]
    ui = FakeUi(files, page_size=2)
    backfill, recorder, _state = make_backfill(ui, tmp_path)

    results = backfill.run()

    assert [item.file_name for item in results] == files
    assert len(recorder.calls) == 5
    assert ui.scrolls


def test_leftover_part_file_is_removed_before_recording(tmp_path: Path) -> None:
    ui = FakeUi(["第一集.mp4"])
    backfill, recorder, state = make_backfill(ui, tmp_path)
    key = state.key(GROUP, "第一集.mp4")
    output_dir = tmp_path / "recordings"
    leftover = output_dir / "群_回放_第一集_20250101_000000.part.mkv"
    leftover.write_bytes(b"partial")
    state.mark(key, "pending", part=leftover)

    backfill.run()

    assert recorder.parts_at_call == [[]]
    assert not leftover.exists()


def test_only_closes_playback_windows_opened_by_backfill(tmp_path: Path) -> None:
    ui = FakeUi(["第一集.mp4"])
    user_window = x11.WindowInfo(0x700001, "用户正在看的回放.mp4", 0, 0, 800, 600, True)
    live_window = x11.WindowInfo(0x700002, "直播", 0, 0, 800, 600, True)
    ui.windows[user_window.window_id] = user_window
    ui.windows[live_window.window_id] = live_window
    ui.images[user_window.window_id] = blank_image()
    ui.images[live_window.window_id] = blank_image()
    backfill, _recorder, _state = make_backfill(ui, tmp_path)

    backfill.run()

    assert ui.closed == ui.opened
    assert user_window.window_id in ui.windows
    assert live_window.window_id in ui.windows
    assert user_window.window_id not in ui.closed
    assert live_window.window_id not in ui.closed
    assert not [
        click for click in ui.clicks if click[0] in (user_window.window_id, live_window.window_id)
    ]


# -- 播放结束判定 -----------------------------------------------------------


class ProgressOcr:
    def __init__(self, texts: list[str | None]) -> None:
        self.texts = list(texts)
        self.calls = 0

    def recognize(
        self,
        image: np.ndarray,
        roi: tuple[int, int, int, int],
        expected: list[str],
    ) -> list[OcrItem]:
        assert expected == [PROGRESS_EXPECTED]
        index = min(self.calls, len(self.texts) - 1)
        self.calls += 1
        text = self.texts[index]
        return [OcrItem(text, (10, 900, 250, 30))] if text else []


class TickingClock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        self.now += 1.0
        return self.now


class CaptureStub:
    def capture(self, window: x11.WindowInfo) -> np.ndarray:
        return blank_image()


PLAYBACK = x11.WindowInfo(0x900001, "回放.mp4", 0, 0, 1360, 960, True)


def make_detector(ocr: ProgressOcr, clock: TickingClock, **kwargs) -> PlaybackEndDetector:
    return PlaybackEndDetector(
        PLAYBACK,
        ocr,
        x11_module=CaptureStub(),
        capture_interval=0.0,
        monotonic=clock.monotonic,
        **kwargs,
    )


def test_progress_stops_when_current_reaches_total() -> None:
    ocr = ProgressOcr(
        ["00:10 / 00:30", "00:20 / 00:30", "00:30 / 00:30", "00:30 / 00:30"]
    )
    clock = TickingClock()
    detector = make_detector(ocr, clock, end_idle_seconds=10)

    assert [detector(), detector(), detector()] == [False, False, True]
    assert ocr.calls == 3


def test_progress_stops_after_idle_seconds_without_change() -> None:
    ocr = ProgressOcr(["00:10 / 00:30"])
    clock = TickingClock()
    detector = make_detector(ocr, clock, end_idle_seconds=10)

    results = [detector() for _ in range(11)]

    assert results[-1] is True
    assert results[:-1] == [False] * 10
    assert ocr.calls == 11


def test_unreadable_progress_stops_on_idle_and_warns(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    ocr = ProgressOcr([None])
    clock = TickingClock()
    detector = make_detector(ocr, clock, end_idle_seconds=10)

    results = [detector() for _ in range(10)]

    assert results[-1] is True
    warnings = [
        record for record in caplog.records if "仅按" in record.getMessage()
    ]
    assert len(warnings) == 1


def test_hard_timeout_stops_even_when_progress_changes() -> None:
    # 当前时间始终小于总时长，但文本每次变化，只能靠硬超时停止。
    texts = [f"00:{index:02d} / 00:30" for index in range(0, 29)]
    ocr = ProgressOcr(texts)
    clock = TickingClock()
    detector = make_detector(
        ocr,
        clock,
        end_idle_seconds=10,
        total_grace_seconds=3,
    )

    calls = 0
    while not detector():
        calls += 1
        assert calls < 200

    # 起始时刻 1s，总时长 30s + 3s 宽限；第 33 次调用 now=34 命中硬超时，
    # 前 32 次返回 False。
    assert calls == 32


# -- 入口与退出码 -----------------------------------------------------------


def write_config(tmp_path: Path, *, replay_enabled: bool) -> Path:
    replay = (
        """
linux:
  replay:
    enabled: true
    group: 目标群
"""
        if replay_enabled
        else ""
    )
    path = tmp_path / "config.yaml"
    path.write_text(
        f"""
output_dir: recordings
log:
  directory: logs
target_groups:
  - 目标群
scan_interval_seconds: 1
{replay}
""",
        encoding="utf-8",
    )
    return path


class PageErrorBackfill:
    def __init__(self, *args) -> None:
        self.args = args

    def run(self):
        raise BackfillPageError("找不到文件夹")


def test_backfill_mode_requires_enabled_replay(tmp_path: Path) -> None:
    path = write_config(tmp_path, replay_enabled=False)

    assert linux_app.run_linux_application(path, mode="backfill") == 2


def test_backfill_page_error_exits_one_and_closes_session(tmp_path: Path) -> None:
    path = write_config(tmp_path, replay_enabled=True)
    ui = FakeUi(["第一集.mp4"])
    session = FakeSession(ui)

    code = linux_app.run_linux_application(
        path,
        mode="backfill",
        session_factory=lambda config: session,
        recorder_factory=lambda *args: FakeRecorder(tmp_path / "recordings"),
        backfill_factory=PageErrorBackfill,
    )

    assert code == 1
    assert session.closed == 1
    assert not (tmp_path / "recordings" / ".linux-backfill-state.json").exists()


def test_main_enables_backfill_mode(tmp_path: Path, monkeypatch) -> None:
    calls: list[str] = []

    def fake_run(*args, **kwargs):
        calls.append(kwargs.get("mode", ""))
        return 0

    monkeypatch.setattr(linux_app, "run_linux_application", fake_run)

    with pytest.raises(SystemExit) as exit_info:
        linux_app.main(["--backfill"])

    assert exit_info.value.code == 0
    assert calls == ["backfill"]
