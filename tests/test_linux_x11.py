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
        self.children: dict[int, list[x11.RawChild]] = {}
        self.buttons: list[tuple[int, int, int, int, int, int, bool]] = []

    def child_windows(self, window_id: int) -> list[x11.RawChild]:
        return list(self.children.get(window_id, []))

    def send_button_event(
        self,
        window_id: int,
        x: int,
        y: int,
        root_x: int,
        root_y: int,
        button: int,
        *,
        pressed: bool,
    ) -> None:
        self.buttons.append((window_id, x, y, root_x, root_y, button, pressed))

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


def test_click_sends_events_to_deepest_child_with_window_local_coordinates() -> None:
    backend = FakeBackend()
    backend.children[0x80001D] = [
        x11.RawChild(0x800100, 10, 20, 800, 600),
    ]
    backend.children[0x800100] = [
        x11.RawChild(0xE00062, 30, 40, 400, 300),
        x11.RawChild(0xE00099, 0, 0, 1, 1),
    ]
    x11.set_backend(backend)
    window = x11.WindowInfo(0x80001D, "钉钉", x=100, y=50, width=800, height=600, mapped=True)

    x11.click(window, 50, 70)

    # 最深命中 0xE00062：窗口局部 (10,10)，root 绝对 (150,120)。
    assert backend.buttons == [
        (0xE00062, 10, 10, 150, 120, x11.BUTTON_LEFT, True),
        (0xE00062, 10, 10, 150, 120, x11.BUTTON_LEFT, False),
    ]
    assert backend.clicks == []
    assert backend.moves == []


def test_click_picks_topmost_overlapping_child() -> None:
    backend = FakeBackend()
    backend.children[0x80001D] = [
        x11.RawChild(0xAA, 0, 0, 100, 100),
        x11.RawChild(0xBB, 0, 0, 100, 100),
    ]
    x11.set_backend(backend)
    window = x11.WindowInfo(0x80001D, "钉钉", 0, 0, 200, 200, mapped=True)

    x11.click(window, 5, 5)

    assert [event[0] for event in backend.buttons] == [0xBB, 0xBB]


def test_click_skips_unmapped_child_and_ignores_points_outside_children() -> None:
    backend = FakeBackend()
    backend.children[0x80001D] = [
        x11.RawChild(0xAA, 0, 0, 100, 100, mapped=False),
    ]
    x11.set_backend(backend)
    window = x11.WindowInfo(0x80001D, "钉钉", 10, 10, 200, 200, mapped=True)

    x11.click(window, 5, 5)

    # 没有可命中的子窗口时完全走旧 XTest 兜底。
    assert backend.buttons == []
    assert backend.clicks == [(15, 15, x11.BUTTON_LEFT)]
    assert backend.moves == [(15, 15)]


def test_click_falls_back_when_backend_has_no_child_api() -> None:
    class NoChildBackend(FakeBackend):
        child_windows = None  # type: ignore[assignment]
        send_button_event = None  # type: ignore[assignment]

    backend = NoChildBackend()
    x11.set_backend(backend)
    window = x11.WindowInfo(0x80001D, "钉钉", 10, 10, 200, 200, mapped=True)

    x11.click(window, 5, 5)

    assert backend.clicks == [(15, 15, x11.BUTTON_LEFT)]


def test_scroll_sends_wheel_buttons_to_deepest_child() -> None:
    backend = FakeBackend()
    backend.children[0x80001D] = [x11.RawChild(0xE00062, 5, 5, 400, 300)]
    x11.set_backend(backend)
    window = x11.WindowInfo(0x80001D, "钉钉", 100, 50, 480, 594, mapped=True)

    x11.scroll(window, 0, 240, at=(240, 297))

    child_x = 240 - 5
    child_y = 297 - 5
    assert backend.buttons == [
        (0xE00062, child_x, child_y, 340, 347, x11.BUTTON_SCROLL_DOWN, True),
        (0xE00062, child_x, child_y, 340, 347, x11.BUTTON_SCROLL_DOWN, False),
        (0xE00062, child_x, child_y, 340, 347, x11.BUTTON_SCROLL_DOWN, True),
        (0xE00062, child_x, child_y, 340, 347, x11.BUTTON_SCROLL_DOWN, False),
    ]
    assert backend.clicks == []


def test_send_button_event_builds_press_release_without_propagation() -> None:
    backend = object.__new__(x11.XlibBackend)
    captured: list[tuple[object, int, int]] = []

    class FakeWindow:
        def send_event(self, message, event_mask=0, propagate=0):
            captured.append((message, event_mask, propagate))

    backend._root = types.SimpleNamespace(id=0x1234)
    backend._window = lambda window_id: FakeWindow()  # type: ignore[method-assign]
    backend._display = types.SimpleNamespace(flush=lambda: None)  # type: ignore[assignment]

    x11.XlibBackend.send_button_event(
        backend, 0xE00062, 7, 8, 207, 208, 1, pressed=True
    )
    x11.XlibBackend.send_button_event(
        backend, 0xE00062, 7, 8, 207, 208, 1, pressed=False
    )

    press, _mask, propagate = captured[0]
    release = captured[1][0]
    assert press.type == 4  # ButtonPress
    assert release.type == 5  # ButtonRelease
    assert press.detail == release.detail == 1
    assert (press.event_x, press.event_y) == (7, 8)
    assert (press.root_x, press.root_y) == (207, 208)
    assert press.state == 0
    assert captured[0][2] == 0 and captured[1][2] == 0


def test_list_dingtalk_windows_can_include_untitled_drawer() -> None:
    backend = FakeBackend(
        [
            raw_window(title=""),
            raw_window(window_id=2, title="钉钉"),
        ]
    )
    x11.set_backend(backend)

    titled = x11.list_dingtalk_windows()
    all_windows = x11.list_dingtalk_windows(include_untitled=True)

    assert [window.window_id for window in titled] == [2]
    assert {window.window_id for window in all_windows} == {0x80001D, 2}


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
