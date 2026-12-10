from __future__ import annotations

import os
import subprocess
import sys
import types
from pathlib import Path

import numpy as np
import pytest

from dingtalk_live_recorder import platform_entry
from dingtalk_live_recorder.linux import x11

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class FakeBackend:
    display_name = ":99"

    def __init__(self, windows: list[x11.RawWindow] | None = None) -> None:
        self.windows = list(windows or [])
        self.moves: list[tuple[int, int]] = []
        self.clicks: list[tuple[int, int, int]] = []
        self.raised: list[int] = []
        self.focused: list[int] = []
        self.sent_deletes: list[int] = []
        self.closed = 0
        self.existing: set[int] = set()
        self.geometries: dict[int, tuple[int, int]] = {}

    def list_windows(self) -> list[x11.RawWindow]:
        return list(self.windows)

    def move_pointer(self, x: int, y: int) -> None:
        self.moves.append((x, y))

    def click(self, x: int, y: int, button: int) -> None:
        self.clicks.append((x, y, button))

    def raise_window(self, window_id: int) -> None:
        self.raised.append(window_id)

    def set_input_focus(self, window_id: int) -> None:
        self.focused.append(window_id)

    def protocols(self, window_id: int) -> tuple[str, ...]:
        for window in self.windows:
            if window.window_id == window_id:
                return window.protocols
        return ()

    def send_delete(self, window_id: int) -> None:
        self.sent_deletes.append(window_id)

    def window_exists(self, window_id: int) -> bool:
        return window_id in self.existing

    def window_geometry(self, window_id: int) -> tuple[int, int] | None:
        return self.geometries.get(window_id)

    def close(self) -> None:
        self.closed += 1



@pytest.fixture(autouse=True)
def isolated_backend():
    x11.set_backend(None)
    yield
    x11.set_backend(None)


def raw_window(
    window_id: int = 0x80001D,
    title: str = "钉钉",
    *,
    x: int = 100,
    y: int = 50,
    width: int = 1022,
    height: int = 640,
    mapped: bool = True,
    wm_class: str = "com.alibabainc.dingtalk com.alibabainc.dingtalk",
    protocols: tuple[str, ...] = (),
) -> x11.RawWindow:
    return x11.RawWindow(
        window_id=window_id,
        title=title,
        x=x,
        y=y,
        width=width,
        height=height,
        mapped=mapped,
        wm_class=wm_class,
        protocols=protocols,
    )


def test_list_dingtalk_windows_filters_and_fills_fields() -> None:
    main = raw_window()
    x11.set_backend(
        FakeBackend(
            [
                main,
                raw_window(window_id=2, title="", wm_class="com.alibabainc.dingtalk"),
                raw_window(window_id=3, title="隐藏窗口", mapped=False),
                raw_window(window_id=4, title="浏览器", wm_class="firefox firefox"),
            ]
        )
    )

    windows = x11.list_dingtalk_windows()

    assert windows == [
        x11.WindowInfo(
            window_id=0x80001D,
            title="钉钉",
            x=100,
            y=50,
            width=1022,
            height=640,
            mapped=True,
        )
    ]


def test_find_main_window_returns_matching_title() -> None:
    x11.set_backend(FakeBackend([raw_window(title="别的窗口"), raw_window()]))

    window = x11.find_main_window()

    assert window.window_id == 0x80001D
    assert window.title == "钉钉"


def test_find_main_window_reports_discovered_titles() -> None:
    x11.set_backend(FakeBackend([raw_window(title="群文件"), raw_window(title="直播间")]))

    with pytest.raises(x11.WindowNotFound) as error:
        x11.find_main_window()

    message = str(error.value)
    assert "钉钉" in message
    assert "群文件" in message
    assert "直播间" in message


def test_click_converts_window_coordinates_to_absolute() -> None:
    backend = FakeBackend()
    x11.set_backend(backend)
    window = x11.WindowInfo(0x80001D, "钉钉", x=100, y=50, width=800, height=600, mapped=True)

    x11.click(window, 20, 30)

    assert backend.moves == [(120, 80)]
    assert backend.clicks == [(120, 80, x11.BUTTON_LEFT)]


@pytest.mark.parametrize("x,y", [(-1, 0), (0, -1), (800, 0), (0, 600)])
def test_click_rejects_coordinates_outside_window(x: int, y: int) -> None:
    backend = FakeBackend()
    x11.set_backend(backend)
    window = x11.WindowInfo(0x80001D, "钉钉", x=0, y=0, width=800, height=600, mapped=True)

    with pytest.raises(ValueError):
        x11.click(window, x, y)

    assert backend.moves == []
    assert backend.clicks == []


def test_scroll_uses_wheel_buttons_at_window_centre() -> None:
    backend = FakeBackend()
    x11.set_backend(backend)
    window = x11.WindowInfo(0x80001D, "钉钉", x=100, y=50, width=800, height=600, mapped=True)

    x11.scroll(window, 0, 120)
    x11.scroll(window, 0, -120)

    assert backend.moves == [(500, 350), (500, 350)]
    assert backend.clicks == [
        (500, 350, x11.BUTTON_SCROLL_DOWN),
        (500, 350, x11.BUTTON_SCROLL_UP),
    ]


def test_focus_raises_then_sets_input_focus() -> None:
    backend = FakeBackend()
    x11.set_backend(backend)
    window = x11.WindowInfo(0x80001D, "钉钉", 0, 0, 1022, 640, True)

    x11.focus(window)

    assert backend.raised == [0x80001D]
    assert backend.focused == [0x80001D]


def test_close_window_sends_single_delete_message_when_supported() -> None:
    backend = FakeBackend([raw_window(protocols=("WM_DELETE_WINDOW", "WM_TAKE_FOCUS"))])
    x11.set_backend(backend)
    window = x11.WindowInfo(0x80001D, "钉钉", 0, 0, 1022, 640, True)

    assert x11.close_window(window) is True
    assert backend.sent_deletes == [0x80001D]


def test_close_window_returns_false_without_delete_protocol() -> None:
    backend = FakeBackend([raw_window(protocols=())])
    x11.set_backend(backend)
    window = x11.WindowInfo(0x80001D, "钉钉", 0, 0, 1022, 640, True)

    assert x11.close_window(window) is False
    assert backend.sent_deletes == []


def test_window_queries_delegate_to_backend() -> None:
    backend = FakeBackend()
    backend.existing.add(0x80001D)
    backend.geometries[0x80001D] = (1022, 640)
    x11.set_backend(backend)

    assert x11.window_exists(0x80001D) is True
    assert x11.window_exists(1) is False
    assert x11.window_geometry(0x80001D) == (1022, 640)
    assert x11.window_geometry(1) is None


def test_capture_builds_ffmpeg_command_and_decodes_bgr(monkeypatch) -> None:
    window = x11.WindowInfo(0x80001D, "钉钉", 0, 0, 3, 2, True)
    frame = np.arange(3 * 2 * 3, dtype=np.uint8).reshape(2, 3, 3)
    commands: list[list[str]] = []

    def fake_run(command, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, frame.tobytes(), b"")

    monkeypatch.setattr(x11.subprocess, "run", fake_run)

    result = x11.capture(window)

    command = commands[0]
    assert command[command.index("-f") + 1] == "x11grab"
    assert "-window_id" in command
    assert command[command.index("-window_id") + 1] == "0x80001d"
    assert command[command.index("-frames:v") + 1] == "1"
    assert command[command.index("-i") + 1] == (os.environ.get("DISPLAY") or ":0")
    np.testing.assert_array_equal(result, frame)


def test_capture_reports_ffmpeg_stderr_on_failure(monkeypatch) -> None:
    window = x11.WindowInfo(0x80001D, "钉钉", 0, 0, 1022, 640, True)

    def fake_run(command, **kwargs):
        return subprocess.CompletedProcess(
            command,
            1,
            b"",
            b"x11grab: Cannot open display :0\nsome detail",
        )

    monkeypatch.setattr(x11.subprocess, "run", fake_run)

    with pytest.raises(x11.WindowCaptureError) as error:
        x11.capture(window)

    assert "Cannot open display :0" in str(error.value)


def test_capture_rejects_unexpected_frame_size(monkeypatch) -> None:
    window = x11.WindowInfo(0x80001D, "钉钉", 0, 0, 4, 2, True)

    def fake_run(command, **kwargs):
        return subprocess.CompletedProcess(command, 0, b"\x00" * 10, b"")

    monkeypatch.setattr(x11.subprocess, "run", fake_run)

    with pytest.raises(x11.WindowCaptureError):
        x11.capture(window)


def test_x11_error_triggers_one_reconnect(monkeypatch) -> None:
    attempts: list[FakeBackend] = []

    class FlakyBackend(FakeBackend):
        def list_windows(self):
            if len(attempts) == 1:
                raise x11.X11Error("connection closed")
            return super().list_windows()

    def factory() -> FakeBackend:
        backend = FlakyBackend([raw_window()])
        attempts.append(backend)
        return backend

    monkeypatch.setattr(x11, "_backend_factory", factory)

    windows = x11.list_dingtalk_windows()

    assert [window.title for window in windows] == ["钉钉"]
    assert len(attempts) == 2
    assert attempts[0].closed == 1


def test_import_does_not_need_display() -> None:
    env = os.environ.copy()
    env.pop("DISPLAY", None)
    env.pop("XAUTHORITY", None)
    env["PYTHONPATH"] = str(PROJECT_ROOT / "src")

    result = subprocess.run(
        [sys.executable, "-c", "import dingtalk_live_recorder.linux.x11"],
        capture_output=True,
        text=True,
        env=env,
    )

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("platform", "module_name"),
    [
        ("linux", "dingtalk_live_recorder.linux.app"),
        ("win32", "dingtalk_live_recorder.app"),
        ("darwin", "dingtalk_live_recorder.app"),
    ],
)
def test_platform_entry_selects_module(monkeypatch, platform: str, module_name: str) -> None:
    calls: list[str] = []
    module = types.ModuleType(module_name)
    module.main = lambda: calls.append(module_name)
    monkeypatch.setitem(sys.modules, module_name, module)
    monkeypatch.setattr(sys, "platform", platform)

    platform_entry.main()

    assert calls == [module_name]


def test_windows_only_tests_are_skipped_not_collection_errors() -> None:
    if sys.platform == "win32":
        pytest.skip("Windows 上这些测试实际执行")

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "tests/test_service.py",
            "tests/test_recorder.py",
        ],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
    )

    # 全部跳过时 pytest 以 5（未收集到测试）退出，同样不是收集期错误。
    assert result.returncode in (0, 5), result.stdout + result.stderr
    assert "2 skipped" in result.stdout
    assert "error" not in result.stdout.lower()
