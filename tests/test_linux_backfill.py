"""回放补录测试：假 X11/OCR/录制器，覆盖抽屉导航、去重、日期过滤、失败续跑与结束判定。"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from datetime import date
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
    parse_file_date,
)
from dingtalk_live_recorder.linux.ocr import OcrItem
from dingtalk_live_recorder.linux.recorder import RecordingAudioSilentError
from dingtalk_live_recorder.linux.state import BackfillState
from dingtalk_live_recorder.linux.ui import normalize_text

MAIN_ID = 0x80001D
MAIN_TITLE = "钉钉"
DRAWER_ID = 0x801000
DRAWER_WIDTH = 480
DRAWER_HEIGHT = 594
GROUP = "目标群"
FOLDER = "回放文件夹"
TODAY = date(2026, 12, 11)
ANCHOR = OcrItem("未读1", (10, 10, 40, 20))
GROUP_BOX = (20, 300, 80, 20)
TAB_BOX = (10, 10, 50, 20)
FOLDER_X = 20
FOLDER_TOP = 120
FOLDER_HEIGHT = 30
FILE_X = 20
FILE_TOP = 200
FILE_HEIGHT = 30
FILE_WIDTH = 300
FOLDER_ICON_POINT = (899, 66)


def blank_image() -> np.ndarray:
    return np.zeros((640, 1022, 3), dtype=np.uint8)


def drawer_image() -> np.ndarray:
    return np.zeros((DRAWER_HEIGHT, DRAWER_WIDTH, 3), dtype=np.uint8)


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
    """同时实现 x11 模块与 OCR 接口：主窗口 + 480x594 群文件抽屉。"""

    def __init__(
        self,
        files: list[str],
        *,
        group: str = GROUP,
        folders: dict[str, list[str]] | None = None,
        replay_folders: list[str] | None = None,
        page_size: int = 3,
        icon_clickable: bool = True,
        tabs_present: bool = True,
        progress_texts: list[str | None] | None = None,
        progress_texts_after_reopen: list[str | None] | None = None,
    ) -> None:
        self.window = x11.WindowInfo(MAIN_ID, MAIN_TITLE, 0, 0, 1022, 640, True)
        self.root_files = list(files)
        self.folders = dict(folders or {})
        self.replay_folders = list(replay_folders or [])
        self.page_size = page_size
        self.offset = 0
        self.current_folder: str | None = None
        self.group = group
        self.group_present = True
        self.folder_present = True
        self.icon_clickable = icon_clickable
        self.tabs_present = tabs_present
        self.progress_texts = (
            list(progress_texts)
            if progress_texts is not None
            else ["00:01 / 30:08"]
        )
        self.progress_texts_after_reopen = (
            list(progress_texts_after_reopen)
            if progress_texts_after_reopen is not None
            else None
        )
        self._progress_calls: dict[int, int] = {}
        self.drawer: x11.WindowInfo | None = None
        self.windows: dict[int, x11.WindowInfo] = {MAIN_ID: self.window}
        self.images: dict[int, np.ndarray] = {MAIN_ID: blank_image()}
        self.clicks: list[tuple[int, int, int]] = []
        self.focuses: list[int] = []
        self.scrolls: list[tuple[int, int, tuple[int, int] | None]] = []
        self.closed: list[int] = []
        self.opened: list[int] = []
        self._next_window_id = 0x900000

    # -- X11 接口 -----------------------------------------------------------

    def list_dingtalk_windows(
        self,
        *,
        include_untitled: bool = False,
    ) -> list[x11.WindowInfo]:
        return [
            window
            for window in self.windows.values()
            if include_untitled or window.title.strip()
        ]

    def capture(self, window: x11.WindowInfo) -> np.ndarray:
        return self.images[window.window_id]

    def click(self, window: x11.WindowInfo, x: int, y: int) -> None:
        self.clicks.append((window.window_id, x, y))
        if window.window_id == MAIN_ID:
            if self.icon_clickable and (x, y) == FOLDER_ICON_POINT:
                self.open_drawer()
            return
        if self.drawer is not None and window.window_id == self.drawer.window_id:
            self._drawer_click(x, y)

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
        self.offset = min(self.offset + self.page_size, len(self._current_files()))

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
        window_id = next(
            (
                candidate
                for candidate, stored in self.images.items()
                if stored is image
            ),
            None,
        )
        if window_id == MAIN_ID:
            if not expected:
                return [ANCHOR]
            if expected == [re.escape(self.group)]:
                return [OcrItem(self.group, GROUP_BOX)] if self.group_present else []
            return []
        if self.drawer is not None and window_id == self.drawer.window_id:
            items = self._drawer_items()
            if not expected:
                return items
            return [
                item
                for item in items
                if any(
                    re.search(pattern, normalize_text(item.text))
                    for pattern in expected
                )
            ]
        if window_id is not None and expected == [PROGRESS_EXPECTED]:
            return self._playback_progress(window_id)
        return []

    def _playback_progress(self, window_id: int) -> list[OcrItem]:
        index = self._progress_calls.get(window_id, 0)
        self._progress_calls[window_id] = index + 1
        texts = self.progress_texts
        if (
            self.progress_texts_after_reopen is not None
            and self.opened
            and window_id != self.opened[0]
        ):
            texts = self.progress_texts_after_reopen
        text = texts[min(index, len(texts) - 1)]
        return [OcrItem(text, (18, 920, 250, 30))] if text else []

    # -- 抽屉与文件状态 -----------------------------------------------------

    def open_drawer(self) -> None:
        if self.drawer is not None:
            return
        self.drawer = x11.WindowInfo(
            DRAWER_ID,
            "",
            0,
            0,
            DRAWER_WIDTH,
            DRAWER_HEIGHT,
            True,
        )
        self.windows[DRAWER_ID] = self.drawer
        self.images[DRAWER_ID] = drawer_image()

    def _current_files(self) -> list[str]:
        if self.current_folder is None:
            return self.root_files
        return self.folders.get(self.current_folder, [])

    def _visible(self) -> list[str]:
        return self._current_files()[self.offset : self.offset + self.page_size]

    def _file_items(self) -> list[OcrItem]:
        return [
            OcrItem(name, (FILE_X, FILE_TOP + index * FILE_HEIGHT, FILE_WIDTH, 20))
            for index, name in enumerate(self._visible())
        ]

    def _folder_items(self) -> list[OcrItem]:
        if self.current_folder is not None or not self.folder_present:
            return []
        return [
            OcrItem(name, (FOLDER_X, FOLDER_TOP + index * FOLDER_HEIGHT, 180, 20))
            for index, name in enumerate(self.folders)
        ]

    def _drawer_items(self) -> list[OcrItem]:
        items = []
        if self.tabs_present:
            items.extend(
                [
                    OcrItem("文件", TAB_BOX),
                    OcrItem("图片及视频", (80, 10, 90, 20)),
                    OcrItem("链接", (190, 10, 50, 20)),
                ]
            )
        items.extend(self._folder_items())
        if self.current_folder is not None:
            items.append(
                OcrItem(f"< {self.group} /{self.current_folder}", (4, 4, 240, 20))
            )
        items.extend(self._file_items())
        return items

    def _drawer_click(self, x: int, y: int) -> None:
        if y < 40:
            if self.current_folder is not None and x < 120:
                self.current_folder = None
                self.offset = 0
            return
        if self.current_folder is None and self.folder_present:
            index = (y - FOLDER_TOP) // FOLDER_HEIGHT
            names = list(self.folders)
            if FOLDER_TOP <= y and 0 <= index < len(names):
                self.current_folder = names[index]
                self.offset = 0
                return
        if y >= FILE_TOP:
            index = (y - FILE_TOP) // FILE_HEIGHT
            visible = self._visible()
            if 0 <= index < len(visible):
                self._open_playback(visible[index])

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


class SilentAudioRecorder(FakeRecorder):
    """写出完整文件后按音频静音抛错，模拟真实录制器的收尾校验。"""

    def record(self, *args, **kwargs) -> Path:
        path = super().record(*args, **kwargs)
        raise RecordingAudioSilentError("录制音频静音: mean_volume=-91.0 dB <= -80 dB")


class DetectorDrivenRecorder(FakeRecorder):
    """像真实录制器一样轮询 stop 检测器，再写出产物。"""

    def __init__(self, output_dir: Path, clock: FakeClock) -> None:
        super().__init__(output_dir)
        self.clock = clock

    def record(
        self,
        window: x11.WindowInfo,
        group_name: str,
        *,
        stop=None,
        output_stem: str | None = None,
        output_path: Path | None = None,
    ) -> Path:
        for _ in range(1000):
            if stop is None or stop():
                break
            self.clock.sleep(2.0)
        else:
            raise RuntimeError("结束检测器未停止")
        return super().record(
            window,
            group_name,
            stop=stop,
            output_stem=output_stem,
            output_path=output_path,
        )


def make_state(output_dir: Path) -> BackfillState:
    return BackfillState(output_dir, probe=lambda path: path.is_file())


def make_backfill(
    ui: FakeUi,
    tmp_path: Path,
    *,
    name_pattern: str = "",
    max_recordings: int = 0,
    days: int = 0,
    recorder: FakeRecorder | None = None,
    state: BackfillState | None = None,
    probe_duration: Callable[[Path], float | None] | None = None,
    clock: FakeClock | None = None,
) -> tuple[ReplayBackfill, FakeRecorder, BackfillState]:
    output_dir = tmp_path / "recordings"
    output_dir.mkdir(parents=True, exist_ok=True)
    config = ReplayConfig(
        enabled=True,
        group=ui.group,
        folders=tuple(ui.replay_folders),
        name_pattern=name_pattern,
        max_recordings_per_run=max_recordings,
        end_idle_seconds=10,
        days=days,
    )
    recorder = recorder or FakeRecorder(output_dir)
    state = state or make_state(output_dir)
    clock = clock or FakeClock()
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
        today=lambda: TODAY,
        playback_timeout=5.0,
        poll_interval=0.5,
        probe_duration=probe_duration or (lambda _path: None),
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


def test_audio_silent_recording_marks_failed_and_keeps_file(tmp_path: Path) -> None:
    ui = FakeUi(["第一集.mp4"], progress_texts=["00:01 / 00:20"])
    recorder = SilentAudioRecorder(tmp_path / "recordings")
    backfill, _recorder, state = make_backfill(
        ui,
        tmp_path,
        recorder=recorder,
        probe_duration=lambda _path: 20.0,
    )
    key = state.key(GROUP, "第一集.mp4")

    results = backfill.run()

    assert [item.status for item in results] == ["failed"]
    assert "音频静音" in results[0].error
    entry = state.entry(key)
    assert entry["status"] == "failed"
    assert "音频静音" in entry["error"]
    assert Path(entry["output"]).exists()
    assert not state.is_done(key)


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
    ui = FakeUi(
        [],
        folders={FOLDER: ["第一集.mp4"]},
        replay_folders=[FOLDER],
    )
    ui.folder_present = False
    backfill, recorder, state = make_backfill(ui, tmp_path)

    with pytest.raises(BackfillPageError, match="文件夹"):
        backfill.run()

    assert recorder.calls == []
    assert state.entries() == {}
    assert not [
        click
        for click in ui.clicks
        if click[0] == DRAWER_ID and click[2] >= FILE_TOP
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


@pytest.mark.parametrize(
    ("file_name", "expected"),
    [
        ("2026-12-10直播答疑.mp4", date(2026, 12, 10)),
        ("20261209答疑.mp4", date(2026, 12, 9)),
        ("前缀2026-12-03平淡期.mp4", date(2026, 12, 3)),
        ("没有日期.mp4", None),
        ("2026-13-40错误.mp4", None),
    ],
)
def test_parse_file_date(file_name: str, expected: date | None) -> None:
    assert parse_file_date(file_name) == expected


def test_drawer_is_opened_from_folder_icon_and_files_clicked_in_drawer(
    tmp_path: Path,
) -> None:
    ui = FakeUi(["第一集.mp4"])
    backfill, recorder, _state = make_backfill(ui, tmp_path)

    backfill.run()

    assert ui.drawer is not None
    assert [click for click in ui.clicks if click[0] == MAIN_ID] == [
        (MAIN_ID, 60, 310),
        (MAIN_ID, *FOLDER_ICON_POINT),
    ]
    assert len(recorder.calls) == 1
    assert [click for click in ui.clicks if click[0] == DRAWER_ID][-1] == (
        DRAWER_ID,
        FILE_X + FILE_WIDTH // 2,
        FILE_TOP + 10,
    )


def test_existing_drawer_is_reused_without_clicking_icon(tmp_path: Path) -> None:
    ui = FakeUi(["第一集.mp4"])
    ui.open_drawer()
    backfill, recorder, _state = make_backfill(ui, tmp_path)

    backfill.run()

    assert (MAIN_ID, *FOLDER_ICON_POINT) not in ui.clicks
    assert len(recorder.calls) == 1


def test_reused_drawer_inside_folder_is_returned_to_root(
    tmp_path: Path,
) -> None:
    ui = FakeUi(
        [],
        folders={"旧目录": ["旧集.mp4"], FOLDER: ["第一集.mp4"]},
        replay_folders=[FOLDER],
    )
    ui.open_drawer()
    ui.current_folder = "旧目录"
    backfill, recorder, _state = make_backfill(ui, tmp_path)

    results = backfill.run()

    assert [item.file_name for item in results] == ["第一集.mp4"]
    assert len(recorder.calls) == 1
    assert ui.current_folder is None


def test_folder_icon_failure_raises_page_error(tmp_path: Path) -> None:
    ui = FakeUi(["第一集.mp4"], icon_clickable=False)
    backfill, recorder, state = make_backfill(ui, tmp_path)

    with pytest.raises(BackfillPageError, match="抽屉"):
        backfill.run()

    assert recorder.calls == []
    assert state.entries() == {}


def test_drawer_without_tabs_is_not_treated_as_file_panel(
    tmp_path: Path,
) -> None:
    ui = FakeUi(["第一集.mp4"], icon_clickable=False, tabs_present=False)
    ui.open_drawer()
    backfill, recorder, _state = make_backfill(ui, tmp_path)

    with pytest.raises(BackfillPageError, match="抽屉"):
        backfill.run()

    assert recorder.calls == []


def test_scans_multiple_folders_and_returns_to_root(tmp_path: Path) -> None:
    ui = FakeUi(
        [],
        folders={"A相册": ["A集.mp4"], "B相册": ["B集.mp4"]},
        replay_folders=["A相册", "B相册"],
    )
    backfill, recorder, _state = make_backfill(ui, tmp_path)

    results = backfill.run()

    assert [item.file_name for item in results] == ["A集.mp4", "B集.mp4"]
    assert len(recorder.calls) == 2
    assert ui.current_folder is None
    # 进入两个文件夹各一次，返回根列表各一次。
    assert sum(1 for click in ui.clicks if click[0] == DRAWER_ID and click[2] < 40) >= 1


def test_days_filter_keeps_recent_and_warns_about_unparsable(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    ui = FakeUi(
        [
            "2026-12-10直播答疑.mp4",
            "2026-12-01旧回放.mp4",
            "20261209答疑.mp4",
            "没有日期.mp4",
        ]
    )
    backfill, recorder, _state = make_backfill(ui, tmp_path, days=3)

    results = backfill.run()

    assert [item.file_name for item in results] == [
        "2026-12-10直播答疑.mp4",
        "20261209答疑.mp4",
    ]
    assert len(recorder.calls) == 2
    assert any(
        "无法从文件名解析日期" in record.getMessage()
        and "没有日期.mp4" in record.getMessage()
        for record in caplog.records
    )


def test_days_zero_does_not_parse_or_drop_files(tmp_path: Path) -> None:
    ui = FakeUi(["没有日期.mp4", "2026-12-01旧回放.mp4"])
    backfill, recorder, _state = make_backfill(ui, tmp_path, days=0)

    results = backfill.run()

    assert [item.file_name for item in results] == [
        "没有日期.mp4",
        "2026-12-01旧回放.mp4",
    ]
    assert len(recorder.calls) == 2


def test_preexisting_matching_window_is_ignored_and_new_one_opened(
    tmp_path: Path,
) -> None:
    ui = FakeUi(["第一集.mp4"])
    existing = x11.WindowInfo(0x700003, "第一集.mp4", 0, 0, 1360, 960, True)
    ui.windows[existing.window_id] = existing
    ui.images[existing.window_id] = blank_image()
    backfill, recorder, state = make_backfill(ui, tmp_path)

    results = backfill.run()

    assert [item.status for item in results] == ["done"]
    assert len(ui.opened) == 1
    assert recorder.calls[0][0] == ui.opened[0]
    assert recorder.calls[0][0] != existing.window_id
    assert existing.window_id not in ui.closed
    assert existing.window_id in ui.windows
    assert not [click for click in ui.clicks if click[0] == existing.window_id]
    assert state.status(state.key(GROUP, "第一集.mp4")) == "done"


# -- 回放起始位置与完整性护栏 -----------------------------------------------


def test_playback_clicks_replay_button_when_initial_position_at_end(
    tmp_path: Path,
) -> None:
    ui = FakeUi(
        ["第一集.mp4"],
        progress_texts=["00:00 / 00:00", "30:08 / 30:08", "00:01 / 30:08"],
    )
    backfill, recorder, state = make_backfill(ui, tmp_path)

    results = backfill.run()

    assert [item.status for item in results] == ["done"]
    assert len(recorder.calls) == 1
    assert recorder.calls[0][0] == ui.opened[0]
    assert ui.clicks[-1] == (ui.opened[0], 544, 935)
    assert state.status(state.key(GROUP, "第一集.mp4")) == "done"


def test_playback_seeks_when_initial_position_in_middle(
    tmp_path: Path,
) -> None:
    ui = FakeUi(
        ["第一集.mp4"],
        progress_texts=["00:10 / 30:08", "00:01 / 30:08"],
    )
    backfill, recorder, state = make_backfill(ui, tmp_path)

    results = backfill.run()

    assert [item.status for item in results] == ["done"]
    assert len(recorder.calls) == 1
    assert ui.clicks[-1] == (ui.opened[0], 20, 890)


def test_playback_reopens_once_when_replay_does_not_recover(
    tmp_path: Path,
) -> None:
    ui = FakeUi(
        ["第一集.mp4"],
        progress_texts=["00:00 / 00:00", "30:08 / 30:08"],
        progress_texts_after_reopen=["00:01 / 30:08"],
    )
    backfill, recorder, state = make_backfill(ui, tmp_path)

    results = backfill.run()

    assert [item.status for item in results] == ["done"]
    assert len(ui.opened) == 2
    assert recorder.calls[0][0] == ui.opened[1]
    assert ui.closed == [ui.opened[0], ui.opened[1]]
    assert [
        click
        for click in ui.clicks
        if click[0] == ui.opened[0] and click[1:] == (544, 935)
    ]
    assert state.status(state.key(GROUP, "第一集.mp4")) == "done"


def test_playback_reopens_once_then_fails_when_still_at_end(
    tmp_path: Path,
) -> None:
    ui = FakeUi(
        ["第一集.mp4"],
        progress_texts=["00:00 / 00:00", "30:08 / 30:08"],
    )
    backfill, recorder, state = make_backfill(ui, tmp_path)
    key = state.key(GROUP, "第一集.mp4")

    results = backfill.run()

    assert [item.status for item in results] == ["failed"]
    assert "无法确认回放起始位置" in results[0].error
    assert recorder.calls == []
    assert len(ui.opened) == 2
    assert ui.closed == [ui.opened[0], ui.opened[1]]
    playback_clicks = [click for click in ui.clicks if click[0] in ui.opened]
    assert playback_clicks == [
        (ui.opened[0], 544, 935),
        (ui.opened[1], 544, 935),
    ]
    entry = state.entry(key)
    assert entry["status"] == "failed"
    assert "无法确认回放起始位置" in entry["error"]
    assert not state.is_done(key)


def test_playback_start_waits_for_total_then_confirms_without_seek(
    tmp_path: Path,
) -> None:
    ui = FakeUi(
        ["第一集.mp4"],
        progress_texts=[None, "00:00 / 00:00", "00:01 / 30:08"],
    )
    backfill, recorder, state = make_backfill(ui, tmp_path)

    results = backfill.run()

    assert [item.status for item in results] == ["done"]
    assert len(recorder.calls) == 1
    assert not [click for click in ui.clicks if click[0] == ui.opened[0]]
    assert state.status(state.key(GROUP, "第一集.mp4")) == "done"


def test_short_recording_is_marked_failed_and_file_kept(
    tmp_path: Path,
) -> None:
    ui = FakeUi(["第一集.mp4"])
    backfill, recorder, state = make_backfill(
        ui,
        tmp_path,
        probe_duration=lambda _path: 0.6,
    )
    key = state.key(GROUP, "第一集.mp4")

    results = backfill.run()

    assert [item.status for item in results] == ["failed"]
    assert "录制时长不足" in results[0].error
    entry = state.entry(key)
    assert entry["status"] == "failed"
    assert "录制时长不足" in entry["error"]
    assert Path(entry["output"]).exists()
    assert not state.is_done(key)


def test_recording_duration_at_least_sixty_percent_is_done(
    tmp_path: Path,
) -> None:
    ui = FakeUi(["第一集.mp4"], progress_texts=["00:01 / 00:20"])
    backfill, recorder, state = make_backfill(
        ui,
        tmp_path,
        probe_duration=lambda _path: 13.0,
    )
    key = state.key(GROUP, "第一集.mp4")

    results = backfill.run()

    assert [item.status for item in results] == ["done"]
    assert len(recorder.calls) == 1
    assert state.status(key) == "done"


def test_normal_progress_to_total_marks_done(tmp_path: Path) -> None:
    ui = FakeUi(
        ["第一集.mp4"],
        progress_texts=["00:01 / 00:20", "00:05 / 00:20", "00:20 / 00:20"],
    )
    clock = FakeClock()
    recorder = DetectorDrivenRecorder(tmp_path / "recordings", clock)
    backfill, _recorder, state = make_backfill(
        ui,
        tmp_path,
        recorder=recorder,
        clock=clock,
        probe_duration=lambda _path: 20.0,
    )
    key = state.key(GROUP, "第一集.mp4")

    results = backfill.run()

    assert [item.status for item in results] == ["done"]
    assert state.status(key) == "done"
    assert state.is_done(key)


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


def test_zero_total_then_progress_does_not_stop() -> None:
    # 播放器刚打开时 00:00 / 00:00，元数据加载后才给出总时长。
    ocr = ProgressOcr(["00:00 / 00:00", "00:00 / 00:00", "00:01 / 30:08"])
    clock = TickingClock()
    detector = make_detector(ocr, clock, end_idle_seconds=10)

    assert [detector(), detector(), detector()] == [False, False, False]


def test_end_looking_progress_before_observed_playback_does_not_stop() -> None:
    # 播放器停在结尾、但从未观察到正常的播放推进时不立即判结束。
    ocr = ProgressOcr(["00:00 / 30:08", "30:08 / 30:08", "30:08 / 30:08"])
    clock = TickingClock()
    detector = make_detector(ocr, clock, end_idle_seconds=10)

    assert [detector(), detector(), detector()] == [False, False, False]


def test_end_requires_current_at_least_half_of_known_total() -> None:
    # 总时长读成 30:00 后，后续噪声把总时长读成 00:05 时不能立即结束。
    ocr = ProgressOcr(["00:20 / 30:00", "00:05 / 00:05"])
    clock = TickingClock()
    detector = make_detector(ocr, clock, end_idle_seconds=10)

    assert [detector(), detector()] == [False, False]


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
    ocr = ProgressOcr(["00:05 / 00:30", None])
    clock = TickingClock()
    detector = make_detector(ocr, clock, end_idle_seconds=10)

    results = [detector() for _ in range(11)]

    assert results[-1] is True
    assert results[:-1] == [False] * 10
    warnings = [
        record for record in caplog.records if "仅按" in record.getMessage()
    ]
    assert len(warnings) == 1


def test_unreadable_progress_never_stops_before_positive_progress() -> None:
    ocr = ProgressOcr([None])
    clock = TickingClock()
    detector = make_detector(ocr, clock, end_idle_seconds=3)

    assert [detector() for _ in range(20)] == [False] * 20
    assert ocr.calls == 20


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
