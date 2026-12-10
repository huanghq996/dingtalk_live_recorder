"""Linux 扫描主循环测试：假 X11/OCR/会话/录制器，不触碰真实窗口与 X 会话。"""

from __future__ import annotations

import logging
from pathlib import Path

import numpy as np
import pytest

from dingtalk_live_recorder import platform_entry
from dingtalk_live_recorder.config import AppConfig
from dingtalk_live_recorder.linux import app as linux_app
from dingtalk_live_recorder.linux import desktop
from dingtalk_live_recorder.linux import session as linux_session
from dingtalk_live_recorder.linux import x11
from dingtalk_live_recorder.linux.ocr import OcrItem

MAIN_ID = 0x80001D
LIVE_ID = 0x900001
ROOM_FULL_ID = 0x900002
MAIN_WINDOW_TITLE = "钉钉"
BANNER_CLICK_X = 600


@pytest.fixture
def logging_capture(caplog):
    caplog.set_level(logging.INFO)
    return caplog


def window(
    window_id: int,
    title: str = MAIN_WINDOW_TITLE,
    *,
    width: int = 1022,
    height: int = 640,
) -> x11.WindowInfo:
    return x11.WindowInfo(window_id, title, 100, 50, width, height, True)


def blank_image() -> np.ndarray:
    return np.zeros((640, 1022, 3), dtype=np.uint8)


class FakeX11:
    def __init__(
        self,
        windows: list[x11.WindowInfo],
        images: dict[int, np.ndarray],
    ) -> None:
        self.windows = list(windows)
        self.images = dict(images)
        self.clicks: list[tuple[int, int, int]] = []
        self.focuses: list[int] = []
        self.closed: list[int] = []
        self.close_succeeds = True
        self.keep_after_close = False
        self.pending_windows: list[x11.WindowInfo] = []

    def find_main_window(self, title: str = MAIN_WINDOW_TITLE) -> x11.WindowInfo:
        for candidate in self.windows:
            if candidate.title == title:
                return candidate
        raise x11.WindowNotFound(title, self.windows)

    def list_dingtalk_windows(self) -> list[x11.WindowInfo]:
        return list(self.windows)

    def capture(self, target: x11.WindowInfo) -> np.ndarray:
        return self.images[target.window_id]

    def click(self, target: x11.WindowInfo, x: int, y: int) -> None:
        self.clicks.append((target.window_id, x, y))
        if x >= BANNER_CLICK_X and self.pending_windows:
            self.windows.append(self.pending_windows.pop(0))

    def focus(self, target: x11.WindowInfo) -> None:
        self.focuses.append(target.window_id)

    def scroll(self, target: x11.WindowInfo, dx: int, dy: int) -> None:
        raise AssertionError("扫描流程不应滚动窗口")

    def close_window(self, target: x11.WindowInfo) -> bool:
        self.closed.append(target.window_id)
        if not self.close_succeeds:
            return False
        if not self.keep_after_close:
            self.windows = [item for item in self.windows if item.window_id != target.window_id]
        return True

    def window_exists(self, window_id: int) -> bool:
        return any(item.window_id == window_id for item in self.windows)


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class FakeOcr:
    """按 expected 与图像身份返回预设结果。"""

    def __init__(self, anchor: list[OcrItem] | None = None) -> None:
        self.anchor = (
            list(anchor)
            if anchor is not None
            else [OcrItem("未读1", (300, 100, 50, 20))]
        )
        self.targets: dict[str, OcrItem] = {}
        self.banner_groups: set[str] = set()
        self.live_image_ids: set[int] = set()
        self.room_full_image_ids: set[int] = set()
        self.current_group: str | None = None
        self.calls: list[tuple[tuple[int, int, int, int], tuple[str, ...]]] = []
        self.closed = 0

    def recognize(
        self,
        image: np.ndarray,
        roi: tuple[int, int, int, int],
        expected: list[str],
    ) -> list[OcrItem]:
        self.calls.append((roi, tuple(expected)))
        if not expected:
            return list(self.anchor)
        if tuple(expected) == ("直播",):
            if id(image) in self.live_image_ids:
                return [OcrItem("直播", (10, 10, 40, 20))]
            return []
        if tuple(expected) == ("人数已满",):
            if id(image) in self.room_full_image_ids:
                return [OcrItem("人数已满", (300, 300, 80, 20))]
            return []
        if any("正在" in item for item in expected):
            if self.current_group in self.banner_groups:
                return [OcrItem("正在直播", (600, 100, 80, 20))]
            return []
        group_name = expected[0].replace("\\", "")
        self.current_group = group_name
        item = self.targets.get(group_name)
        return [item] if item is not None else []

    def close(self) -> None:
        self.closed += 1


def make_session(
    x11_module: FakeX11,
    ocr: FakeOcr,
    clock: FakeClock,
    *,
    live_window_timeout: float = 10.0,
    activator: object | None = None,
) -> linux_session.LinuxDingTalkSession:
    return linux_session.LinuxDingTalkSession(
        x11_module.windows[0],
        ocr,
        x11_module=x11_module,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        live_window_timeout=live_window_timeout,
        activator=activator,
    )


def make_scan_session() -> tuple[
    FakeX11,
    FakeOcr,
    FakeClock,
    linux_session.LinuxDingTalkSession,
]:
    main = window(MAIN_ID)
    x11_module = FakeX11(
        [main],
        {
            MAIN_ID: blank_image(),
            LIVE_ID: blank_image(),
            ROOM_FULL_ID: blank_image(),
        },
    )
    ocr = FakeOcr()
    clock = FakeClock()
    session = make_session(x11_module, ocr, clock)
    return x11_module, ocr, clock, session


class PaintingActivator:
    def __init__(self, x11_module: FakeX11) -> None:
        self._x11 = x11_module
        self.calls = 0

    def show_main_window(self) -> None:
        self.calls += 1
        self._x11.images[MAIN_ID] = np.full((640, 1022, 3), 239, dtype=np.uint8)


class FailingActivator:
    def __init__(self) -> None:
        self.calls = 0

    def show_main_window(self) -> None:
        self.calls += 1


def test_capture_main_recovers_black_window_through_activator() -> None:
    main = window(MAIN_ID)
    x11_module = FakeX11([main], {MAIN_ID: blank_image()})
    activator = PaintingActivator(x11_module)
    session = make_session(x11_module, FakeOcr(), FakeClock(), activator=activator)

    image = session.capture_main()

    assert float(image.mean()) == 239
    assert activator.calls == 1


def test_capture_main_raises_when_window_stays_black() -> None:
    main = window(MAIN_ID)
    x11_module = FakeX11([main], {MAIN_ID: blank_image()})
    activator = FailingActivator()
    clock = FakeClock()
    session = make_session(x11_module, FakeOcr(), clock, activator=activator)

    with pytest.raises(desktop.MainWindowUnavailableError, match="全黑"):
        session.capture_main()

    assert activator.calls == 1
    assert clock.sleeps == [0.5] * 10


def test_capture_main_without_activator_keeps_old_behaviour() -> None:
    main = window(MAIN_ID)
    x11_module = FakeX11([main], {MAIN_ID: blank_image()})
    session = make_session(x11_module, FakeOcr(), FakeClock())

    assert float(session.capture_main().mean()) == 0.0


def queue_window(
    x11_module: FakeX11,
    ocr: FakeOcr,
    window_id: int,
    *,
    title: str,
    live_marker: bool = False,
    room_full: bool = False,
) -> None:
    x11_module.pending_windows.append(window(window_id, title))
    if live_marker:
        ocr.live_image_ids.add(id(x11_module.images[window_id]))
    if room_full:
        ocr.room_full_image_ids.add(id(x11_module.images[window_id]))


def test_scan_returns_live_window_with_marker() -> None:
    x11_module, ocr, _clock, session = make_scan_session()
    ocr.targets["小品种"] = OcrItem("小品种", (260, 300, 80, 20))
    ocr.banner_groups.add("小品种")
    queue_window(x11_module, ocr, LIVE_ID, title="直播", live_marker=True)

    result = session.scan(("小品种",))

    assert result is not None
    assert result.group_name == "小品种"
    assert result.window_id == LIVE_ID
    # 先点群聊，再点「正在直播」横幅。
    assert [click[0] for click in x11_module.clicks] == [MAIN_ID, MAIN_ID]
    assert MAIN_ID in x11_module.focuses


def test_scan_skips_room_full_group_and_returns_next_live_group(logging_capture) -> None:
    x11_module, ocr, _clock, session = make_scan_session()
    ocr.targets["第一个群"] = OcrItem("第一个群", (260, 300, 80, 20))
    ocr.targets["第二个群"] = OcrItem("第二个群", (260, 380, 80, 20))
    ocr.banner_groups.update({"第一个群", "第二个群"})
    queue_window(x11_module, ocr, ROOM_FULL_ID, title="提示", room_full=True)
    queue_window(x11_module, ocr, LIVE_ID, title="直播", live_marker=True)

    result = session.scan(("第一个群", "第二个群"))

    assert result is not None
    assert result.group_name == "第二个群"
    assert result.window_id == LIVE_ID
    assert ROOM_FULL_ID in x11_module.closed
    assert any(
        record.levelno == logging.INFO and "人数已满" in record.getMessage()
        for record in logging_capture.records
    )


def test_scan_returns_none_and_warns_when_live_window_times_out(logging_capture) -> None:
    x11_module, ocr, clock, session = make_scan_session()
    ocr.targets["小品种"] = OcrItem("小品种", (260, 300, 80, 20))
    ocr.banner_groups.add("小品种")

    assert session.scan(("小品种",)) is None
    assert clock.now >= 10.0
    assert any(
        record.levelno == logging.WARNING and "未确认进入直播界面" in record.getMessage()
        for record in logging_capture.records
    )


def test_scan_raises_when_all_groups_unrecognized(logging_capture) -> None:
    _x11_module, _ocr, _clock, session = make_scan_session()

    with pytest.raises(linux_session.AllGroupsUnrecognizedError):
        session.scan(("小品种", "公司群"))

    assert any(
        record.levelno == logging.WARNING and "未识别到目标群聊" in record.getMessage()
        for record in logging_capture.records
    )


def test_close_summary_windows_only_closes_matching_titles() -> None:
    windows = [
        window(1, MAIN_WINDOW_TITLE),
        window(2, "统计"),
        window(3, "2026-12-10直播答疑.mp4"),
        window(4, "直播详情"),
        window(5, "直播结束"),
        window(6, "微信"),
    ]
    x11_module = FakeX11(windows, {})
    clock = FakeClock()

    closed = linux_session.close_summary_windows(
        x11_module=x11_module,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )

    assert closed == 3
    assert x11_module.closed == [2, 4, 5]
    assert x11_module.window_exists(1)
    assert x11_module.window_exists(3)
    assert x11_module.window_exists(6)


def test_close_summary_windows_warns_and_counts_zero_on_unsupported_protocol(
    logging_capture,
) -> None:
    x11_module = FakeX11([window(2, "统计")], {})
    x11_module.close_succeeds = False

    closed = linux_session.close_summary_windows(
        x11_module=x11_module,
        sleep=lambda seconds: None,
        monotonic=lambda: 0.0,
    )

    assert closed == 0
    assert any(
        record.levelno == logging.WARNING and "概览窗口" in record.getMessage()
        for record in logging_capture.records
    )


def test_close_summary_windows_warns_on_timeout(logging_capture) -> None:
    x11_module = FakeX11([window(2, "直播详情")], {})
    x11_module.keep_after_close = True
    clock = FakeClock()

    closed = linux_session.close_summary_windows(
        x11_module=x11_module,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )

    assert closed == 0
    assert clock.now >= 5.0
    assert any(
        record.levelno == logging.WARNING and "超时" in record.getMessage()
        for record in logging_capture.records
    )


class SummaryFakeX11:
    """概览窗清理用假 X 后端，可分别注入枚举/关闭/复核异常。"""

    def __init__(
        self,
        windows: list[x11.WindowInfo],
        *,
        close_error: Exception | None = None,
        list_error: Exception | None = None,
        exists_error: Exception | None = None,
        keep_after_close: bool = False,
    ) -> None:
        self.windows = list(windows)
        self.close_error = close_error
        self.list_error = list_error
        self.exists_error = exists_error
        self.keep_after_close = keep_after_close
        self.requested: list[int] = []

    def list_dingtalk_windows(self) -> list[x11.WindowInfo]:
        if self.list_error is not None:
            raise self.list_error
        return list(self.windows)

    def close_window(self, target: x11.WindowInfo) -> bool:
        self.requested.append(target.window_id)
        if self.close_error is not None:
            raise self.close_error
        if not self.keep_after_close:
            self.windows = [w for w in self.windows if w.window_id != target.window_id]
        return True

    def window_exists(self, window_id: int) -> bool:
        if self.exists_error is not None:
            raise self.exists_error
        return any(w.window_id == window_id for w in self.windows)


@pytest.mark.parametrize(
    (
        "case",
        "windows",
        "exclude_window_ids",
        "close_error",
        "list_error",
        "exists_error",
        "keep_after_close",
        "expected_closed",
        "expected_requested",
    ),
    [
        pytest.param(
            "回放窗标题含概览关键词也不关闭",
            [
                window(1, MAIN_WINDOW_TITLE),
                window(2, "统计"),
                window(3, "2026直播结束.mp4"),
            ],
            (),
            None,
            None,
            None,
            False,
            1,
            [2],
            id="replay-title-with-summary-keyword",
        ),
        pytest.param(
            "排除主窗口 id",
            [window(7, "直播详情")],
            (7,),
            None,
            None,
            None,
            False,
            0,
            [],
            id="exclude-main-window",
        ),
        pytest.param(
            "close_window 抛异常只警告",
            [window(2, "统计")],
            (),
            RuntimeError("窗口已销毁"),
            None,
            None,
            False,
            0,
            [2],
            id="close-raises",
        ),
        pytest.param(
            "枚举窗口抛异常只警告",
            [window(2, "统计")],
            (),
            None,
            RuntimeError("X 连接失效"),
            None,
            False,
            0,
            [],
            id="list-raises",
        ),
        pytest.param(
            "复核抛异常只警告",
            [window(2, "直播结束")],
            (),
            None,
            None,
            RuntimeError("X 连接失效"),
            True,
            0,
            [2],
            id="exists-raises",
        ),
    ],
)
def test_close_summary_windows_behaviour(
    logging_capture,
    case: str,
    windows: list[x11.WindowInfo],
    exclude_window_ids: tuple[int, ...],
    close_error: Exception | None,
    list_error: Exception | None,
    exists_error: Exception | None,
    keep_after_close: bool,
    expected_closed: int,
    expected_requested: list[int],
) -> None:
    x11_module = SummaryFakeX11(
        windows,
        close_error=close_error,
        list_error=list_error,
        exists_error=exists_error,
        keep_after_close=keep_after_close,
    )
    clock = FakeClock()

    closed = linux_session.close_summary_windows(
        x11_module=x11_module,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        exclude_window_ids=exclude_window_ids,
    )

    assert closed == expected_closed, case
    assert x11_module.requested == expected_requested, case
    if close_error is not None or list_error is not None or exists_error is not None:
        assert any(
            record.levelno == logging.WARNING and "概览窗口" in record.getMessage()
            for record in logging_capture.records
        ), case


class FakeMonitorSession:
    def __init__(self, results: list[linux_session.LiveWindow | None]) -> None:
        self.results = list(results)
        self.scans: list[tuple[str, ...]] = []
        self.closed = 0
        self.window = window(MAIN_ID)

    def scan(self, groups: tuple[str, ...]) -> linux_session.LiveWindow | None:
        self.scans.append(tuple(groups))
        return self.results.pop(0) if self.results else None

    def close(self) -> None:
        self.closed += 1


class FakeRecorder:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[tuple[int, str]] = []

    def record(self, target: x11.WindowInfo, group_name: str) -> None:
        self.calls.append((target.window_id, group_name))
        if self.fail:
            raise RuntimeError("磁盘写入失败")


def make_config(tmp_path: Path) -> AppConfig:
    return AppConfig(
        output_dir=tmp_path / "recordings",
        target_groups=("第一个群", "第二个群"),
        log_dir=tmp_path / "logs",
        log_retention_days=7,
        scan_interval_seconds=15,
    )


def live_window() -> linux_session.LiveWindow:
    return linux_session.LiveWindow("第一个群", window(LIVE_ID, "直播"))


def test_monitor_scans_in_order_records_once_and_closes_summary(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    session = FakeMonitorSession([live_window()])
    recorder = FakeRecorder()
    closes: list[int] = []
    sleeps: list[float] = []

    linux_app.run_linux_monitor(
        config,
        session,
        recorder,
        sleep=sleeps.append,
        max_scans=1,
        close_summary=lambda: closes.append(1),
    )

    assert session.scans == [config.target_groups]
    assert recorder.calls == [(LIVE_ID, "第一个群")]
    assert len(closes) == 1
    assert sleeps == []


def test_monitor_keeps_running_when_recording_fails(tmp_path: Path, logging_capture) -> None:
    config = make_config(tmp_path)
    session = FakeMonitorSession([live_window(), live_window()])
    recorder = FakeRecorder(fail=True)
    closes: list[int] = []

    linux_app.run_linux_monitor(
        config,
        session,
        recorder,
        sleep=lambda seconds: None,
        max_scans=2,
        close_summary=lambda: closes.append(1),
    )

    assert len(recorder.calls) == 2
    assert len(closes) == 2
    assert any(
        record.levelno == logging.ERROR and "录制失败" in record.getMessage()
        for record in logging_capture.records
    )


def test_monitor_honours_max_scans_and_sleeps_between_scans(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    session = FakeMonitorSession([None, None, None])
    sleeps: list[float] = []

    linux_app.run_linux_monitor(
        config,
        session,
        FakeRecorder(),
        sleep=sleeps.append,
        max_scans=3,
        close_summary=lambda: 0,
    )

    assert len(session.scans) == 3
    assert sleeps == [config.scan_interval_seconds, config.scan_interval_seconds]


def test_monitor_default_summary_close_excludes_main_window(
    tmp_path: Path, monkeypatch
) -> None:
    config = make_config(tmp_path)
    session = FakeMonitorSession([live_window()])
    captured: list[dict] = []

    def fake_close(**kwargs) -> int:
        captured.append(kwargs)
        return 0

    monkeypatch.setattr(linux_app, "close_summary_windows", fake_close)

    linux_app.run_linux_monitor(
        config,
        session,
        FakeRecorder(),
        sleep=lambda seconds: None,
        max_scans=1,
    )

    assert captured == [{"exclude_window_ids": (MAIN_ID,)}]


def test_monitor_propagates_keyboard_interrupt_after_closing_summary(
    tmp_path: Path,
) -> None:
    config = make_config(tmp_path)
    session = FakeMonitorSession([live_window()])
    closes: list[int] = []

    class InterruptingRecorder:
        def record(self, target: x11.WindowInfo, group_name: str) -> None:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        linux_app.run_linux_monitor(
            config,
            session,
            InterruptingRecorder(),
            sleep=lambda seconds: None,
            max_scans=1,
            close_summary=lambda: closes.append(1),
        )

    assert closes == [1]


def _write_valid_config(tmp_path: Path) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(
        """
output_dir: recordings
log:
  directory: logs
target_groups:
  - 第一个群
scan_interval_seconds: 1
""",
        encoding="utf-8",
    )
    return path


def test_run_linux_application_maps_config_error_to_exit_code_2(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("target_groups: []\n", encoding="utf-8")

    assert linux_app.run_linux_application(path) == 2


@pytest.mark.parametrize(
    "startup_error",
    [
        linux_session.LinuxStartupError("窗口不可用"),
        x11.WindowNotFound(MAIN_WINDOW_TITLE, []),
        desktop.MainWindowUnavailableError("主窗口截图持续全黑"),
    ],
)
def test_run_linux_application_maps_window_unavailable_to_exit_code_3(
    tmp_path: Path,
    startup_error: Exception,
) -> None:
    path = _write_valid_config(tmp_path)

    def session_factory(config):
        raise startup_error

    def recorder_factory(*args):
        raise AssertionError("启动失败时不应创建录制器")

    assert (
        linux_app.run_linux_application(
            path,
            session_factory=session_factory,
            recorder_factory=recorder_factory,
        )
        == 3
    )


def test_run_linux_application_maps_all_groups_unrecognized_to_exit_code_4(
    tmp_path: Path,
) -> None:
    path = _write_valid_config(tmp_path)

    class Session:
        def __init__(self) -> None:
            self.closed = False

        def scan(self, groups):
            raise linux_session.AllGroupsUnrecognizedError("全部不可识别")

        def close(self) -> None:
            self.closed = True

    session = Session()

    code = linux_app.run_linux_application(
        path,
        session_factory=lambda config: session,
        recorder_factory=lambda *args: FakeRecorder(),
    )

    assert code == 4
    assert session.closed


def test_run_linux_application_exits_zero_on_ctrl_c(tmp_path: Path) -> None:
    path = _write_valid_config(tmp_path)

    class Session:
        def __init__(self) -> None:
            self.closed = False

        def scan(self, groups):
            raise KeyboardInterrupt

        def close(self) -> None:
            self.closed = True

    session = Session()

    code = linux_app.run_linux_application(
        path,
        session_factory=lambda config: session,
        recorder_factory=lambda *args: FakeRecorder(),
    )

    assert code == 0
    assert session.closed


def test_run_linux_application_exits_zero_when_recording_interrupted(
    tmp_path: Path, monkeypatch
) -> None:
    path = _write_valid_config(tmp_path)
    closes: list[dict] = []
    monkeypatch.setattr(
        linux_app,
        "close_summary_windows",
        lambda **kwargs: closes.append(kwargs) or 0,
    )

    class Session:
        def __init__(self) -> None:
            self.window = window(MAIN_ID)
            self.closed = False

        def scan(self, groups):
            return live_window()

        def close(self) -> None:
            self.closed = True

    class InterruptingRecorder:
        def record(self, target: x11.WindowInfo, group_name: str) -> None:
            raise KeyboardInterrupt

    session = Session()

    code = linux_app.run_linux_application(
        path,
        session_factory=lambda config: session,
        recorder_factory=lambda *args: InterruptingRecorder(),
    )

    assert code == 0
    assert session.closed
    assert len(closes) == 1


def test_linux_entry_module_exposes_main() -> None:
    module = platform_entry.load_entry_module("linux")

    assert module is linux_app
    assert callable(module.main)
