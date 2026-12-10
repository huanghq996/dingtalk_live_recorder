"""主窗口可用性：空画面时通过 SNI DBusMenu「打开钉钉」请求钉钉重绘。

钉钉关到托盘后 X 顶层窗口仍然 mapped，但截图全黑；SNI 菜单里的「打开钉钉」
会让主窗口重新显示。本模块只发这一个菜单事件，不发 WM_DELETE、不重启钉钉。
真实实现走 ``gdbus`` 子进程；测试注入假适配层，不连真实 D-Bus。
"""

from __future__ import annotations

import logging
import re
import subprocess
import time
from collections.abc import Callable
from typing import Any, Protocol

from . import x11

LOGGER = logging.getLogger(__name__)

WATCHER_DEST = "org.kde.StatusNotifierWatcher"
WATCHER_PATH = "/StatusNotifierWatcher"
SNI_ITEM_INTERFACE = "org.kde.StatusNotifierItem"
MENU_INTERFACE = "com.canonical.dbusmenu"
OPEN_MENU_LABEL = "打开钉钉"
DINGTALK_SNI_ID = "com.alibabainc.dingtalk"
GDBUS_TIMEOUT_SECONDS = 3.0
MAIN_WINDOW_RETRY_SECONDS = 5.0
MAIN_WINDOW_POLL_SECONDS = 0.5

_QUOTED = re.compile(r"'([^']*)'")
_LABELED_ITEM = re.compile(r"\((\d+), \{([^{}]*)\}")


class MainWindowUnavailableError(RuntimeError):
    """主窗口截图全零且 SNI 菜单无法让它重绘。"""


class MainWindowActivator(Protocol):
    """请求钉钉显示主窗口。"""

    def show_main_window(self) -> None: ...


def parse_sni_items(output: str) -> list[str]:
    """从 ``gdbus`` 的 ``(<['a', 'b']>,)`` 输出里取 StatusNotifierItem 名字。"""
    return [value for value in _QUOTED.findall(output) if value]


def find_menu_item_id(layout: str, label: str) -> int | None:
    """在 DBusMenu GetLayout 文本里找 label 对应的菜单项 id。"""
    for item_id, properties in _LABELED_ITEM.findall(layout):
        match = re.search(r"'label':\s*<'([^']*)'>", properties)
        if match is not None and match.group(1) == label:
            return int(item_id)
    return None


class SniMenuActivator:
    """用 ``gdbus`` 调用 SNI DBusMenu，点击「打开钉钉」。"""

    def __init__(
        self,
        runner: Callable[..., Any] = subprocess.run,
        timeout: float = GDBUS_TIMEOUT_SECONDS,
    ) -> None:
        self._runner = runner
        self._timeout = timeout

    def _call(self, dest: str, path: str, method: str, *args: str) -> str:
        command = [
            "gdbus",
            "call",
            "--session",
            "--dest",
            dest,
            "--object-path",
            path,
            "--method",
            method,
            "--",
            *args,
        ]
        try:
            completed = self._runner(
                command,
                capture_output=True,
                check=False,
                timeout=self._timeout,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise MainWindowUnavailableError(f"调用 gdbus 失败: {error}") from error
        if completed.returncode != 0:
            stderr = completed.stderr.decode("utf-8", "replace").strip()
            raise MainWindowUnavailableError(
                f"gdbus {method} 失败（退出码 {completed.returncode}）: {stderr}"
            )
        return completed.stdout.decode("utf-8", "replace")

    def _property(self, dest: str, path: str, interface: str, name: str) -> str:
        output = self._call(
            dest,
            path,
            "org.freedesktop.DBus.Properties.Get",
            interface,
            name,
        )
        values = _QUOTED.findall(output)
        return values[0] if values else ""

    def _find_item(self) -> str:
        listed = self._call(
            WATCHER_DEST,
            WATCHER_PATH,
            "org.freedesktop.DBus.Properties.Get",
            WATCHER_DEST,
            "RegisteredStatusNotifierItems",
        )
        candidates = parse_sni_items(listed)
        for candidate in candidates:
            try:
                item_id = self._property(
                    candidate,
                    "/StatusNotifierItem",
                    SNI_ITEM_INTERFACE,
                    "Id",
                )
            except MainWindowUnavailableError:
                continue
            if item_id == DINGTALK_SNI_ID or item_id == x11.DEFAULT_MAIN_WINDOW_TITLE:
                return candidate
        raise MainWindowUnavailableError("SNI 里没有钉钉托盘项")

    def show_main_window(self) -> None:
        dest = self._find_item()
        menu_path = self._property(
            dest,
            "/StatusNotifierItem",
            SNI_ITEM_INTERFACE,
            "Menu",
        ) or "/MenuBar"
        layout = self._call(
            dest,
            menu_path,
            f"{MENU_INTERFACE}.GetLayout",
            "0",
            "-1",
            "['label']",
        )
        item_id = find_menu_item_id(layout, OPEN_MENU_LABEL)
        if item_id is None:
            raise MainWindowUnavailableError(
                f"SNI 菜单里没有「{OPEN_MENU_LABEL}」"
            )
        self._call(
            dest,
            menu_path,
            f"{MENU_INTERFACE}.Event",
            str(item_id),
            "clicked",
            "<0>",
            "uint32 0",
        )
        LOGGER.info("已通过 SNI 菜单请求显示钉钉主窗口: id=%s", item_id)


def is_blank(image: Any) -> bool:
    """截图是否全零（钉钉关到托盘后 XWayland 仍返回全黑画面）。"""
    return image is None or image.size == 0 or not bool(image.any())


def ensure_main_window_visible(
    window: x11.WindowInfo,
    *,
    x11_module: Any = x11,
    activator: MainWindowActivator,
    initial: Any = None,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    timeout: float = MAIN_WINDOW_RETRY_SECONDS,
    interval: float = MAIN_WINDOW_POLL_SECONDS,
) -> Any:
    """截图全零时请求 SNI 菜单显示主窗口并轮询；超时抛明确错误。"""
    image = initial if initial is not None else x11_module.capture(window)
    if not is_blank(image):
        return image
    try:
        activator.show_main_window()
    except Exception:
        LOGGER.warning("通过 SNI 菜单显示主窗口失败", exc_info=True)
    deadline = monotonic() + timeout
    while True:
        if monotonic() >= deadline:
            break
        sleep(interval)
        image = x11_module.capture(window)
        if not is_blank(image):
            LOGGER.info("主窗口已重新绘制: window_id=0x%x", window.window_id)
            return image
    raise MainWindowUnavailableError(
        f"主窗口截图持续全黑，SNI 菜单仍无法让它显示: 0x{window.window_id:x}"
    )
