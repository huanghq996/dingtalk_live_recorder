"""主窗口恢复测试：假 D-Bus 适配层与假 X11，不连真实会话。"""

from __future__ import annotations

import subprocess

import numpy as np
import pytest

from dingtalk_live_recorder.linux import desktop, x11

WINDOW = x11.WindowInfo(0x80001D, "钉钉", 0, 0, 1022, 640, True)


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class FakeX11:
    def __init__(self, images: list[np.ndarray]) -> None:
        self.images = list(images)
        self.captures = 0

    def capture(self, window: x11.WindowInfo) -> np.ndarray:
        index = min(self.captures, len(self.images) - 1)
        self.captures += 1
        return self.images[index]


class FakeActivator:
    def __init__(self, error: Exception | None = None) -> None:
        self.calls = 0
        self.error = error

    def show_main_window(self) -> None:
        self.calls += 1
        if self.error is not None:
            raise self.error


def black() -> np.ndarray:
    return np.zeros((10, 10, 3), dtype=np.uint8)


def painted() -> np.ndarray:
    return np.full((10, 10, 3), 239, dtype=np.uint8)


def test_visible_window_returns_without_activation() -> None:
    activator = FakeActivator()
    x11_module = FakeX11([painted()])

    image = desktop.ensure_main_window_visible(
        WINDOW,
        x11_module=x11_module,
        activator=activator,
        sleep=FakeClock().sleep,
    )

    assert image.mean() == 239
    assert activator.calls == 0


def test_blank_window_activates_and_returns_redrawn_frame() -> None:
    activator = FakeActivator()
    clock = FakeClock()
    x11_module = FakeX11([black(), black(), painted()])

    image = desktop.ensure_main_window_visible(
        WINDOW,
        x11_module=x11_module,
        activator=activator,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        timeout=5.0,
        interval=0.5,
    )

    assert image.mean() == 239
    assert activator.calls == 1
    assert clock.sleeps == [0.5, 0.5]


def test_activation_failure_still_polls_for_redraw() -> None:
    activator = FakeActivator(RuntimeError("no bus"))
    clock = FakeClock()
    x11_module = FakeX11([black(), painted()])

    image = desktop.ensure_main_window_visible(
        WINDOW,
        x11_module=x11_module,
        activator=activator,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )

    assert image.mean() == 239
    assert activator.calls == 1


def test_persistent_black_window_raises_after_timeout() -> None:
    activator = FakeActivator()
    clock = FakeClock()
    x11_module = FakeX11([black()])

    with pytest.raises(desktop.MainWindowUnavailableError, match="全黑"):
        desktop.ensure_main_window_visible(
            WINDOW,
            x11_module=x11_module,
            activator=activator,
            sleep=clock.sleep,
            monotonic=clock.monotonic,
            timeout=5.0,
            interval=0.5,
        )

    assert activator.calls == 1
    assert clock.sleeps == [0.5] * 10
    assert x11_module.captures == 11  # 首次 + 10 次轮询


def test_is_blank_treats_all_zero_pixels_as_blank() -> None:
    assert desktop.is_blank(None)
    assert desktop.is_blank(np.zeros((0, 0, 3), dtype=np.uint8))
    assert desktop.is_blank(black())
    assert not desktop.is_blank(painted())
    dark = black()
    dark[0, 0, 0] = 1
    assert not desktop.is_blank(dark)


def test_parse_sni_items_reads_registered_names() -> None:
    output = (
        "(<['org.kde.StatusNotifierItem-1', "
        "':1.57@/org/ayatana/NotificationItem/tray'],>,)"
    )
    assert desktop.parse_sni_items(output) == [
        "org.kde.StatusNotifierItem-1",
        ":1.57@/org/ayatana/NotificationItem/tray",
    ]


def test_find_menu_item_id_matches_label_only() -> None:
    layout = (
        "(uint32 1, (0, {'children-display': <'submenu'>}, ["
        "<(5, {'label': <'打开钉钉'>}, @av [])>, "
        "<(4, {'label': <'打开钉钉副本'>}, @av [])>, "
        "<(3, {'label': <'设置'>, 'enabled': <true>}, @av [])>]))"
    )

    assert desktop.find_menu_item_id(layout, "打开钉钉") == 5
    assert desktop.find_menu_item_id(layout, "设置") == 3
    assert desktop.find_menu_item_id(layout, "不存在") is None


class Completed:
    def __init__(self, stdout: str, returncode: int = 0) -> None:
        self.stdout = stdout.encode()
        self.stderr = b""
        self.returncode = returncode


def test_sni_activator_clicks_open_menu_item() -> None:
    commands: list[list[str]] = []

    def runner(command, *, capture_output, check, timeout):
        commands.append(list(command))
        method = command[command.index("--method") + 1]
        if command[-1] == "RegisteredStatusNotifierItems":
            return Completed("(<['org.kde.StatusNotifierItem-2466962-1'],>,)")
        if method.endswith("Properties.Get") and command[-1] == "Id":
            return Completed("(<'com.alibabainc.dingtalk'>,)")
        if method.endswith("Properties.Get") and command[-1] == "Menu":
            return Completed("(<objectpath '/MenuBar'>,)")
        if method.endswith("GetLayout"):
            return Completed(
                "(uint32 1, (0, {'children-display': <'submenu'>}, ["
                "<(5, {'label': <'打开钉钉'>}, @av [])>]))"
            )
        if method.endswith(".Event"):
            return Completed("()")
        raise AssertionError(f"未预期命令: {command}")

    activator = desktop.SniMenuActivator(runner=runner)

    activator.show_main_window()

    event = commands[-1]
    assert event[-4:] == ["5", "clicked", "<0>", "uint32 0"]
    assert event[event.index("--method") + 1] == "com.canonical.dbusmenu.Event"


def test_sni_activator_reports_missing_tray_item() -> None:
    def runner(command, *, capture_output, check, timeout):
        return Completed("(<['org.kde.StatusNotifierItem-9'],>,)")

    activator = desktop.SniMenuActivator(runner=runner)

    with pytest.raises(desktop.MainWindowUnavailableError, match="没有钉钉托盘项"):
        activator.show_main_window()


def test_sni_activator_wraps_gdbus_failure() -> None:
    def runner(command, *, capture_output, check, timeout):
        raise subprocess.TimeoutExpired(cmd="gdbus", timeout=timeout)

    activator = desktop.SniMenuActivator(runner=runner)

    with pytest.raises(desktop.MainWindowUnavailableError, match="调用 gdbus 失败"):
        activator.show_main_window()
