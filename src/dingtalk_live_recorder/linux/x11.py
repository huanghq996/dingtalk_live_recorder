"""Linux 窗口层：枚举钉钉顶层窗口，截图、点击、滚动、聚焦与关闭。

除 :func:`capture` 走 ffmpeg 子进程外，其余操作都经由 :class:`WindowBackend`
的抽象；真实实现是 python-xlib，测试注入假后端即可在没有图形会话的机器上运行。
导入本模块不会建立 X 连接。
"""

from __future__ import annotations

import logging
import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol, TypeVar

import numpy as np

LOGGER = logging.getLogger(__name__)

_T = TypeVar("_T")

DINGTALK_WM_CLASS = "com.alibabainc.dingtalk"
DEFAULT_MAIN_WINDOW_TITLE = "钉钉"
DEFAULT_DISPLAY = ":0"
CAPTURE_TIMEOUT_SECONDS = 10
STDERR_SUMMARY_LIMIT = 600
SCROLL_STEP_PIXELS = 120
BUTTON_LEFT = 1
BUTTON_SCROLL_UP = 4
BUTTON_SCROLL_DOWN = 5
BUTTON_SCROLL_LEFT = 6
BUTTON_SCROLL_RIGHT = 7
WM_DELETE_WINDOW = "WM_DELETE_WINDOW"
MAX_WINDOW_DEPTH = 16


class WindowNotFound(LookupError):
    """没有找到符合标题的钉钉窗口。"""

    def __init__(self, title: str, windows: list[WindowInfo]) -> None:
        self.title = title
        self.discovered_titles = tuple(window.title for window in windows)
        super().__init__(title, self.discovered_titles)

    def __str__(self) -> str:
        titles = "、".join(self.discovered_titles) if self.discovered_titles else "无"
        return f"未找到标题为「{self.title}」的钉钉窗口；已发现窗口标题: {titles}"


class WindowCaptureError(RuntimeError):
    """ffmpeg 截图失败。"""


class X11Error(RuntimeError):
    """X 协议调用失败（连接被回收或请求出错）。"""


@dataclass(frozen=True)
class WindowInfo:
    window_id: int
    title: str
    x: int
    y: int
    width: int
    height: int
    mapped: bool


@dataclass(frozen=True)
class RawWindow:
    """后端返回的原始窗口信息。"""

    window_id: int
    title: str
    x: int
    y: int
    width: int
    height: int
    mapped: bool
    wm_class: str = ""
    protocols: tuple[str, ...] = ()


@dataclass(frozen=True)
class RawChild:
    """子窗口几何：``x``/``y`` 相对父窗口，mapped 只保留可见子窗口。"""

    window_id: int
    x: int
    y: int
    width: int
    height: int
    mapped: bool = True


class WindowBackend(Protocol):
    """窗口层依赖的最小 X 操作集合。"""

    display_name: str

    def list_windows(self) -> list[RawWindow]: ...

    def move_pointer(self, x: int, y: int) -> None: ...

    def click(self, x: int, y: int, button: int) -> None: ...

    def child_windows(self, window_id: int) -> list[RawChild]: ...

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
    ) -> None: ...

    def raise_window(self, window_id: int) -> None: ...

    def set_input_focus(self, window_id: int) -> None: ...

    def protocols(self, window_id: int) -> tuple[str, ...]: ...

    def send_delete(self, window_id: int) -> None: ...

    def window_exists(self, window_id: int) -> bool: ...

    def window_geometry(self, window_id: int) -> tuple[int, int] | None: ...

    def close(self) -> None: ...


_display_override: str | None = None
_backend_instance: WindowBackend | None = None


def _resolved_display() -> str:
    return _display_override or os.environ.get("DISPLAY") or DEFAULT_DISPLAY


def set_display(display: str | None) -> None:
    """覆盖截图与 X 连接使用的 DISPLAY；空值表示继续继承环境变量。"""
    global _display_override
    _display_override = display or None


def get_display() -> str:
    """当前使用的 DISPLAY（考虑 :func:`set_display` 覆盖与环境变量）。"""
    return _resolved_display()


def set_backend(backend: WindowBackend | None) -> None:
    """注入假后端（测试用）；传 None 恢复为惰性建立的真实连接。"""
    global _backend_instance
    _backend_instance = backend


def _create_backend() -> WindowBackend:
    return XlibBackend(_resolved_display())


_backend_factory: Callable[[], WindowBackend] = _create_backend


def _get_backend() -> WindowBackend:
    global _backend_instance
    if _backend_instance is None:
        _backend_instance = _backend_factory()
    return _backend_instance


def _reset_backend() -> None:
    global _backend_instance
    backend, _backend_instance = _backend_instance, None
    if backend is not None:
        try:
            backend.close()
        except Exception:  # 关闭失败的旧连接不影响重连
            LOGGER.debug("关闭旧 X 连接失败", exc_info=True)


def _with_backend(operation: Callable[[WindowBackend], _T]) -> _T:
    """执行一次 X 操作；失败时重连一次，避免连接被服务器回收后整轮失效。"""
    try:
        return operation(_get_backend())
    except X11Error:
        LOGGER.warning("X 调用失败，重连后重试一次", exc_info=True)
        _reset_backend()
        return operation(_get_backend())


def list_dingtalk_windows(*, include_untitled: bool = False) -> list[WindowInfo]:
    """列出钉钉顶层窗口：WM_CLASS 匹配、mapped 为真。

    默认要求标题非空；群文件抽屉等 CEF 窗口没有标题，需要
    ``include_untitled=True`` 才能枚举到。
    """

    def operation(backend: WindowBackend) -> list[WindowInfo]:
        windows = []
        for raw in backend.list_windows():
            if DINGTALK_WM_CLASS not in raw.wm_class:
                continue
            if not include_untitled and not raw.title.strip():
                continue
            if not raw.mapped:
                continue
            windows.append(
                WindowInfo(
                    window_id=raw.window_id,
                    title=raw.title,
                    x=raw.x,
                    y=raw.y,
                    width=raw.width,
                    height=raw.height,
                    mapped=raw.mapped,
                )
            )
        return windows

    return _with_backend(operation)  # type: ignore[return-value]


def find_main_window(title: str = DEFAULT_MAIN_WINDOW_TITLE) -> WindowInfo:
    windows = list_dingtalk_windows()
    for window in windows:
        if window.title == title:
            return window
    raise WindowNotFound(title, windows)


def _deepest_child(
    backend: WindowBackend,
    window_id: int,
    x: int,
    y: int,
) -> tuple[int, int, int] | None:
    """沿窗口树找到包含 (x, y) 的最深可见子窗口，返回其局部坐标。"""
    lookup = getattr(backend, "child_windows", None)
    if lookup is None:
        return None
    current_id, local_x, local_y = window_id, x, y
    for _ in range(MAX_WINDOW_DEPTH):
        children = lookup(current_id)
        hit = None
        # XQueryTree 按自底向上返回，倒序取最上层的可见子窗口。
        for child in reversed(list(children)):
            if not child.mapped:
                continue
            if (
                child.x <= local_x < child.x + child.width
                and child.y <= local_y < child.y + child.height
            ):
                hit = child
                break
        if hit is None:
            break
        local_x -= hit.x
        local_y -= hit.y
        current_id = hit.window_id
    if current_id == window_id:
        return None
    return current_id, local_x, local_y


def _send_button_presses(
    window: WindowInfo,
    x: int,
    y: int,
    button: int,
    presses: int,
) -> bool:
    """把按下/抬起发给鼠标下的最深子窗口；不可用时返回 False 交给 XTest 兜底。"""
    if presses <= 0:
        return False
    try:
        backend = _get_backend()
        sender = getattr(backend, "send_button_event", None)
        if sender is None:
            return False
        hit = _deepest_child(backend, window.window_id, x, y)
        if hit is None:
            return False
        child_id, local_x, local_y = hit
        root_x = window.x + x
        root_y = window.y + y
        for _ in range(presses):
            sender(
                child_id,
                local_x,
                local_y,
                root_x,
                root_y,
                button,
                pressed=True,
            )
            sender(
                child_id,
                local_x,
                local_y,
                root_x,
                root_y,
                button,
                pressed=False,
            )
        return True
    except Exception:
        LOGGER.warning("X11 send_event 输入失败，回退 XTest", exc_info=True)
        return False


def click(window: WindowInfo, x: int, y: int) -> None:
    """点击窗口内坐标：优先 send_event 给最深子窗口，失败回退 XTest。"""
    if not 0 <= x < window.width or not 0 <= y < window.height:
        raise ValueError(
            f"点击坐标超出窗口范围: ({x}, {y}) 不在 {window.width}x{window.height} 内"
        )
    if _send_button_presses(window, x, y, BUTTON_LEFT, 1):
        return
    absolute_x = window.x + x
    absolute_y = window.y + y

    def operation(backend: WindowBackend) -> None:
        backend.move_pointer(absolute_x, absolute_y)
        backend.click(absolute_x, absolute_y, BUTTON_LEFT)

    _with_backend(operation)


def scroll(
    window: WindowInfo,
    dx: int,
    dy: int,
    *,
    at: tuple[int, int] | None = None,
) -> None:
    """用滚轮按钮 4/5（垂直）与 6/7（水平）滚动；``at`` 指定窗口内滚动位置。"""
    if dx == 0 and dy == 0:
        return
    if at is None:
        local_x = window.width // 2
        local_y = window.height // 2
    else:
        local_x, local_y = at
        if not 0 <= local_x < window.width or not 0 <= local_y < window.height:
            raise ValueError(
                f"滚动坐标超出窗口范围: ({local_x}, {local_y}) "
                f"不在 {window.width}x{window.height} 内"
            )

    vertical = 0
    if dy:
        vertical = BUTTON_SCROLL_DOWN if dy > 0 else BUTTON_SCROLL_UP
        if _send_button_presses(window, local_x, local_y, vertical, _scroll_notches(dy)):
            vertical = 0
    horizontal = 0
    if dx:
        horizontal = BUTTON_SCROLL_RIGHT if dx > 0 else BUTTON_SCROLL_LEFT
        if _send_button_presses(window, local_x, local_y, horizontal, _scroll_notches(dx)):
            horizontal = 0
    if not vertical and not horizontal:
        return

    center_x = window.x + local_x
    center_y = window.y + local_y

    def operation(backend: WindowBackend) -> None:
        backend.move_pointer(center_x, center_y)
        if vertical:
            for _ in range(_scroll_notches(dy)):
                backend.click(center_x, center_y, vertical)
        if horizontal:
            for _ in range(_scroll_notches(dx)):
                backend.click(center_x, center_y, horizontal)

    _with_backend(operation)


def _scroll_notches(delta: int) -> int:
    return max(1, abs(delta) // SCROLL_STEP_PIXELS) if delta else 0


def focus(window: WindowInfo) -> None:
    def operation(backend: WindowBackend) -> None:
        backend.raise_window(window.window_id)
        backend.set_input_focus(window.window_id)

    _with_backend(operation)


def close_window(window: WindowInfo) -> bool:
    """发送 WM_DELETE_WINDOW；窗口不声明该协议时返回 False。"""

    def operation(backend: WindowBackend) -> bool:
        if WM_DELETE_WINDOW not in backend.protocols(window.window_id):
            return False
        backend.send_delete(window.window_id)
        return True

    return bool(_with_backend(operation))


def window_exists(window_id: int) -> bool:
    return bool(_with_backend(lambda backend: backend.window_exists(window_id)))


def window_geometry(window_id: int) -> tuple[int, int] | None:
    return _with_backend(lambda backend: backend.window_geometry(window_id))  # type: ignore[return-value]


def capture(window: WindowInfo) -> np.ndarray:
    """用 ffmpeg 抓取一帧窗口内容，返回 BGR ndarray。"""
    return capture_window(window, _resolved_display())


def build_capture_command(window: WindowInfo, display: str) -> list[str]:
    return [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-f",
        "x11grab",
        "-window_id",
        f"0x{window.window_id:x}",
        "-i",
        display,
        "-frames:v",
        "1",
        "-f",
        "image2pipe",
        "-pix_fmt",
        "bgr24",
        "-vcodec",
        "rawvideo",
        "pipe:1",
    ]


def capture_window(window: WindowInfo, display: str) -> np.ndarray:
    command = build_capture_command(window, display)
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            check=False,
            timeout=CAPTURE_TIMEOUT_SECONDS,
        )
    except FileNotFoundError as error:
        raise WindowCaptureError("找不到 ffmpeg，无法截图") from error
    except subprocess.TimeoutExpired as error:
        raise WindowCaptureError(
            f"ffmpeg 截图超时（{CAPTURE_TIMEOUT_SECONDS}s）"
        ) from error

    if completed.returncode != 0:
        stderr = completed.stderr.decode("utf-8", "replace").strip()
        summary = stderr[-STDERR_SUMMARY_LIMIT:] if stderr else "ffmpeg 无错误输出"
        raise WindowCaptureError(
            f"ffmpeg 截图失败（退出码 {completed.returncode}）: {summary}"
        )

    expected_bytes = window.width * window.height * 3
    if len(completed.stdout) != expected_bytes:
        raise WindowCaptureError(
            "ffmpeg 截图尺寸不符: "
            f"期望 {window.width}x{window.height}（{expected_bytes} 字节），"
            f"实际 {len(completed.stdout)} 字节"
        )
    return (
        np.frombuffer(completed.stdout, dtype=np.uint8)
        .reshape(window.height, window.width, 3)
        .copy()
    )


class XlibBackend:
    """python-xlib 实现；用到时才建立连接。"""

    def __init__(self, display_name: str) -> None:
        try:
            from Xlib import display as xdisplay

            self.display_name = display_name
            self._display = xdisplay.Display(display_name)
            self._root = self._display.screen().root
        except Exception as error:  # Xlib 的异常类型随版本不同，统一包装
            raise X11Error(f"连接 X 显示 {display_name} 失败: {error}") from error

    def _atom(self, name: str) -> int:
        return self._display.intern_atom(name)

    def _window(self, window_id: int):
        return self._display.create_resource_object("window", window_id)

    def list_windows(self) -> list[RawWindow]:
        from Xlib import X, Xatom

        try:
            property_ = self._root.get_full_property(
                self._atom("_NET_CLIENT_LIST"), Xatom.WINDOW
            )
            if property_ is not None:
                window_ids = list(property_.value)
            else:
                window_ids = [
                    window.id for window in self._root.query_tree().children
                ]
            windows = []
            for window_id in window_ids:
                raw = self._describe(window_id)
                if raw is not None:
                    windows.append(raw)
            self._display.flush()
            return windows
        except X11Error:
            raise
        except Exception as error:
            raise X11Error(f"枚举窗口失败: {error}") from error

    def _describe(self, window_id: int) -> RawWindow | None:
        from Xlib import X
        from Xlib.error import XError

        try:
            window = self._window(window_id)
            attributes = window.get_attributes()
            if attributes.map_state != X.IsViewable:
                return RawWindow(window_id, "", 0, 0, 0, 0, False)
            title_property = window.get_full_property(
                self._atom("_NET_WM_NAME"), self._atom("UTF8_STRING")
            )
            title = ""
            if title_property is not None:
                value = title_property.value
                if isinstance(value, bytes):
                    title = value.decode("utf-8", "replace")
                else:
                    title = str(value)
            wm_class = ""
            class_pair = window.get_wm_class()
            if class_pair:
                wm_class = " ".join(str(part) for part in class_pair if part)
            geometry = window.get_geometry()
            translated = self._root.translate_coords(window, 0, 0)
            return RawWindow(
                window_id=window_id,
                title=title,
                x=translated.x,
                y=translated.y,
                width=geometry.width,
                height=geometry.height,
                mapped=True,
                wm_class=wm_class,
                protocols=self._protocols(window),
            )
        except XError:
            # 枚举期间窗口被销毁属于正常现象，跳过该窗口。
            return None
        except Exception as error:
            # 连接被回收等错误必须抛出，交给上层重连一次。
            raise X11Error(f"读取窗口 {window_id} 失败: {error}") from error

    def _protocols(self, window) -> tuple[str, ...]:
        from Xlib import Xatom
        from Xlib.error import XError

        try:
            property_ = window.get_full_property(
                self._atom("WM_PROTOCOLS"), Xatom.ATOM
            )
        except XError:
            return ()
        if property_ is None:
            return ()
        names = []
        for atom in property_.value:
            try:
                names.append(self._display.get_atom_name(atom))
            except XError:
                continue
        return tuple(names)

    def move_pointer(self, x: int, y: int) -> None:
        from Xlib import X
        from Xlib.ext import xtest

        try:
            xtest.fake_input(self._display, X.MotionNotify, x=x, y=y)
            self._display.sync()
        except Exception as error:
            raise X11Error(f"移动指针失败: {error}") from error

    def click(self, x: int, y: int, button: int) -> None:
        from Xlib import X
        from Xlib.ext import xtest

        try:
            xtest.fake_input(self._display, X.ButtonPress, button)
            xtest.fake_input(self._display, X.ButtonRelease, button)
            self._display.sync()
        except Exception as error:
            raise X11Error(f"点击失败（{x}, {y}, button={button}）: {error}") from error

    def child_windows(self, window_id: int) -> list[RawChild]:
        from Xlib import X
        from Xlib.error import BadWindow, XError

        try:
            tree = self._window(window_id).query_tree()
        except BadWindow:
            return []
        except Exception as error:
            raise X11Error(f"查询窗口 {window_id} 子树失败: {error}") from error
        children = []
        for child in tree.children:
            try:
                if child.get_attributes().map_state != X.IsViewable:
                    continue
                geometry = child.get_geometry()
            except XError:
                continue
            children.append(
                RawChild(
                    window_id=child.id,
                    x=geometry.x,
                    y=geometry.y,
                    width=geometry.width,
                    height=geometry.height,
                )
            )
        return children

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
        from Xlib import X
        from Xlib.protocol import event

        event_class = event.ButtonPress if pressed else event.ButtonRelease
        try:
            window = self._window(window_id)
            message = event_class(
                detail=button,
                time=X.CurrentTime,
                root=self._root.id,
                window=window_id,
                same_screen=1,
                child=X.NONE,
                root_x=root_x,
                root_y=root_y,
                event_x=x,
                event_y=y,
                state=0,
            )
            window.send_event(message, event_mask=X.NoEventMask, propagate=0)
            self._display.flush()
        except Exception as error:
            kind = "ButtonPress" if pressed else "ButtonRelease"
            raise X11Error(
                f"发送 {kind} 到窗口 {window_id} 失败: {error}"
            ) from error

    def raise_window(self, window_id: int) -> None:
        from Xlib import X

        try:
            self._window(window_id).configure(stack_mode=X.Above)
            self._display.sync()
        except Exception as error:
            raise X11Error(f"置顶窗口 {window_id} 失败: {error}") from error

    def set_input_focus(self, window_id: int) -> None:
        from Xlib import X

        try:
            self._display.set_input_focus(
                self._window(window_id), X.RevertToParent, X.CurrentTime
            )
            self._display.sync()
        except Exception as error:
            raise X11Error(f"聚焦窗口 {window_id} 失败: {error}") from error

    def protocols(self, window_id: int) -> tuple[str, ...]:
        try:
            return self._protocols(self._window(window_id))
        except Exception as error:
            raise X11Error(f"读取窗口 {window_id} 协议失败: {error}") from error

    def send_delete(self, window_id: int) -> None:
        from Xlib import X
        from Xlib.protocol import event

        try:
            window = self._window(window_id)
            message = event.ClientMessage(
                window=window,
                client_type=self._atom("WM_PROTOCOLS"),
                data=(32, [self._atom(WM_DELETE_WINDOW), X.CurrentTime, 0, 0, 0]),
            )
            window.send_event(message, event_mask=X.NoEventMask)
            self._display.flush()
        except Exception as error:
            raise X11Error(f"发送关闭消息到窗口 {window_id} 失败: {error}") from error

    def window_exists(self, window_id: int) -> bool:
        from Xlib.error import BadWindow

        try:
            self._window(window_id).get_attributes()
            return True
        except BadWindow:
            return False
        except Exception as error:
            raise X11Error(f"查询窗口 {window_id} 失败: {error}") from error

    def window_geometry(self, window_id: int) -> tuple[int, int] | None:
        from Xlib.error import BadWindow

        try:
            geometry = self._window(window_id).get_geometry()
            return geometry.width, geometry.height
        except BadWindow:
            return None
        except Exception as error:
            raise X11Error(f"查询窗口 {window_id} 几何失败: {error}") from error

    def close(self) -> None:
        try:
            self._display.close()
        except Exception:
            pass
