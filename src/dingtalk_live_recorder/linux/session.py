"""Linux 钉钉会话：扫描群聊直播、等待直播窗口、处理人数已满与关闭概览窗口。

只通过构造注入的 ``x11_module`` 与 ``ocr`` 碰外部系统；测试可换成假实现，
不依赖真实 X 会话，也不对用户窗口做任何写操作。
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from ..config import LinuxConfig
from . import x11
from .desktop import SniMenuActivator, ensure_main_window_visible
from .ocr import LinuxOcr
from .ui import (
    ROOM_FULL_TEXT,
    build_banner_roi,
    build_conversation_roi,
    find_anchor_pair,
    find_live_banner,
    find_live_marker,
    find_room_full,
    find_target,
)

LOGGER = logging.getLogger(__name__)

GROUP_CLICK_SETTLE_SECONDS = 0.8
LIVE_WINDOW_TIMEOUT_SECONDS = 10.0
LIVE_WINDOW_POLL_INTERVAL_SECONDS = 0.5
LIVE_MARKER_ROI_HEIGHT = 90
LIVE_MARKER_EXPECTED = ["直播"]
LIVE_BANNER_EXPECTED = [r"正在\s*直播"]
ROOM_FULL_EXPECTED = [ROOM_FULL_TEXT]
SUMMARY_TITLE_PATTERN = re.compile(r"统计|直播详情|直播结束")
SUMMARY_CLOSE_TIMEOUT_SECONDS = 5.0
SUMMARY_CLOSE_POLL_INTERVAL_SECONDS = 0.2
REPLAY_TITLE_PATTERN = re.compile(r"\.(mp4|mkv|avi|mov|flv|ts)$", re.IGNORECASE)


class AllGroupsUnrecognizedError(RuntimeError):
    """配置的群聊全部无法识别。"""


class LinuxStartupError(RuntimeError):
    """Linux 钉钉窗口或 OCR 初始化失败。"""


@dataclass(frozen=True)
class LiveWindow:
    group_name: str
    window: x11.WindowInfo

    @property
    def window_id(self) -> int:
        return self.window.window_id


@dataclass(frozen=True)
class _GroupInspection:
    recognized: bool
    live_window: LiveWindow | None = None
    room_full: bool = False
    timed_out: bool = False


class LinuxDingTalkSession:
    def __init__(
        self,
        window: x11.WindowInfo,
        ocr: Any,
        *,
        x11_module: Any = x11,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        live_window_timeout: float = LIVE_WINDOW_TIMEOUT_SECONDS,
        poll_interval: float = LIVE_WINDOW_POLL_INTERVAL_SECONDS,
        activator: Any | None = None,
    ) -> None:
        self._window = window
        self._ocr = ocr
        self._x11 = x11_module
        self._sleep = sleep
        self._monotonic = monotonic
        self._live_window_timeout = live_window_timeout
        self._poll_interval = poll_interval
        self._activator = activator
        self._conversation_roi: tuple[int, int, int, int] | None = None

    @property
    def window(self) -> x11.WindowInfo:
        return self._window

    @property
    def ocr(self) -> Any:
        """供回放补录复用的 OCR 实例。"""
        return self._ocr

    @classmethod
    def open(cls, config: LinuxConfig) -> "LinuxDingTalkSession":
        ocr = None
        try:
            x11.set_display(config.display)
            window = x11.find_main_window()
            x11.focus(window)
            activator = SniMenuActivator()
            ensure_main_window_visible(window, activator=activator)
            ocr = LinuxOcr()
        except Exception as error:
            if ocr is not None:
                ocr.close()
            raise LinuxStartupError(f"初始化 Linux 钉钉会话失败: {error}") from error
        LOGGER.info(
            "使用钉钉窗口: window_id=0x%x, title=%r, geometry=%sx%s",
            window.window_id,
            window.title,
            window.width,
            window.height,
        )
        return cls(window, ocr, activator=activator)

    def close(self) -> None:
        ocr, self._ocr = self._ocr, None
        self._conversation_roi = None
        if ocr is not None:
            try:
                ocr.close()
            except Exception:  # 关闭失败不应阻塞退出
                LOGGER.warning("关闭 OCR 失败", exc_info=True)

    def scan(self, groups: tuple[str, ...]) -> LiveWindow | None:
        """按优先级扫描群聊；人数已满的群跳过，直播超时返回 None。"""
        self._x11.focus(self._window)
        self._locate_conversation_roi()
        recognized_count = 0
        for group_name in groups:
            inspection = self._inspect_group(group_name)
            if not inspection.recognized:
                continue
            recognized_count += 1
            if inspection.live_window is not None:
                return inspection.live_window
            if inspection.room_full:
                continue
            if inspection.timed_out:
                return None
        if recognized_count == 0:
            raise AllGroupsUnrecognizedError(
                "配置的群聊全部无法识别: " + ", ".join(groups)
            )
        return None

    def capture_main(self) -> Any:
        """抓主窗口；全零时先尝试 SNI 菜单恢复，避免对黑屏做 OCR。"""
        image = self._x11.capture(self._window)
        if self._activator is None:
            return image
        return ensure_main_window_visible(
            self._window,
            x11_module=self._x11,
            activator=self._activator,
            initial=image,
            sleep=self._sleep,
            monotonic=self._monotonic,
        )

    def _locate_conversation_roi(self) -> None:
        image = self.capture_main()
        image_height, image_width = image.shape[:2]
        anchor_roi = (
            0,
            0,
            min(image_width, max(500, image_width // 2)),
            min(image_height, max(180, image_height // 3)),
        )
        items = self._ocr.recognize(image, anchor_roi, [])
        anchor = find_anchor_pair(items, image_width, image_height)
        self._conversation_roi = build_conversation_roi(
            anchor,
            items,
            image_width,
            image_height,
        )

    def _inspect_group(self, group_name: str) -> _GroupInspection:
        image = self.capture_main()
        image_height, image_width = image.shape[:2]
        if self._conversation_roi is None:
            raise RuntimeError("会话列表区域尚未定位")
        items = self._ocr.recognize(
            image,
            self._conversation_roi,
            [re.escape(group_name)],
        )
        target = find_target(items, group_name)
        if target is None:
            LOGGER.warning("未识别到目标群聊: %s", group_name)
            return _GroupInspection(recognized=False)

        x, y, width, height = target.box
        self._x11.focus(self._window)
        self._x11.click(self._window, x + width // 2, y + height // 2)
        LOGGER.info("已点击群聊: %s", group_name)
        self._sleep(GROUP_CLICK_SETTLE_SECONDS)

        group_image = self.capture_main()
        group_height, group_width = group_image.shape[:2]
        if group_height != image_height:
            self._conversation_roi = None
            raise RuntimeError("钉钉窗口尺寸在扫描期间改变")
        banner_roi = build_banner_roi(
            self._conversation_roi,
            group_width,
            group_height,
        )
        banner_items = self._ocr.recognize(group_image, banner_roi, LIVE_BANNER_EXPECTED)
        banner = find_live_banner(banner_items)
        if banner is None:
            LOGGER.info("群聊当前未直播: %s", group_name)
            return _GroupInspection(recognized=True)

        LOGGER.info("检测到群聊直播: %s", group_name)
        before_ids = {window.window_id for window in self._x11.list_dingtalk_windows()}
        x, y, width, height = banner.box
        self._x11.click(self._window, x + width // 2, y + height // 2)
        status, live_window = self._wait_for_live_window(group_name, before_ids)
        return _GroupInspection(
            recognized=True,
            live_window=live_window,
            room_full=status == "room_full",
            timed_out=status == "timeout",
        )

    def _new_windows(self, before_ids: set[int]) -> list[x11.WindowInfo]:
        return [
            window
            for window in self._x11.list_dingtalk_windows()
            if window.window_id not in before_ids
            and window.window_id != self._window.window_id
        ]

    def _wait_for_live_window(
        self,
        group_name: str,
        before_ids: set[int],
    ) -> tuple[str, LiveWindow | None]:
        deadline = self._monotonic() + self._live_window_timeout
        while self._monotonic() < deadline:
            new_windows = self._new_windows(before_ids)
            for window in new_windows:
                image = self._x11.capture(window)
                image_height, image_width = image.shape[:2]
                marker_roi = (
                    0,
                    0,
                    image_width,
                    min(image_height, LIVE_MARKER_ROI_HEIGHT),
                )
                items = self._ocr.recognize(image, marker_roi, LIVE_MARKER_EXPECTED)
                marker = find_live_marker(items)
                if marker is not None:
                    LOGGER.info(
                        "已进入直播窗口: group=%s, window_id=0x%x, marker=%r",
                        group_name,
                        window.window_id,
                        marker.text,
                    )
                    return "live", LiveWindow(group_name=group_name, window=window)
            if self._has_room_full(new_windows):
                LOGGER.info("群聊人数已满，跳过并继续下一个群: %s", group_name)
                self._close_leftover_windows(new_windows)
                return "room_full", None
            self._sleep(self._poll_interval)
        LOGGER.warning("10 秒内未确认进入直播界面，本轮扫描放弃: %s", group_name)
        return "timeout", None

    def _has_room_full(self, windows: list[x11.WindowInfo]) -> bool:
        for window in [*windows, self._window]:
            image = self._x11.capture(window)
            image_height, image_width = image.shape[:2]
            items = self._ocr.recognize(
                image,
                (0, 0, image_width, image_height),
                ROOM_FULL_EXPECTED,
            )
            if find_room_full(items) is not None:
                return True
        return False

    def _close_leftover_windows(self, windows: list[x11.WindowInfo]) -> None:
        for window in windows:
            if window.window_id == self._window.window_id:
                continue
            if REPLAY_TITLE_PATTERN.search(window.title):
                continue
            if self._x11.close_window(window):
                LOGGER.info("已关闭人数已满提示窗: %s", window.title)
            else:
                LOGGER.warning("人数已满提示窗不支持关闭协议: %s", window.title)


def close_summary_windows(
    timeout: float = SUMMARY_CLOSE_TIMEOUT_SECONDS,
    *,
    x11_module: Any = x11,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    exclude_window_ids: Iterable[int] = (),
) -> int:
    """关闭标题匹配「统计/直播详情/直播结束」的钉钉窗口，返回确认关闭数。

    ``exclude_window_ids`` 用于排除主窗口；标题带播放文件扩展名的窗口一律跳过。
    枚举、关闭与复核的 X 异常只记 WARNING，不影响后续扫描。
    """
    excluded = set(exclude_window_ids)
    try:
        windows = x11_module.list_dingtalk_windows()
    except Exception:
        LOGGER.warning("枚举钉钉窗口失败，跳过概览窗口清理", exc_info=True)
        return 0
    targets = [
        window
        for window in windows
        if window.window_id not in excluded
        and not REPLAY_TITLE_PATTERN.search(window.title)
        and SUMMARY_TITLE_PATTERN.search(window.title)
    ]
    closed = 0
    for window in targets:
        try:
            supported = x11_module.close_window(window)
        except Exception:
            LOGGER.warning("关闭概览窗口失败: %s", window.title, exc_info=True)
            continue
        if not supported:
            LOGGER.warning("概览窗口不支持关闭协议，保持原样: %s", window.title)
            continue
        deadline = monotonic() + timeout
        while True:
            try:
                exists = x11_module.window_exists(window.window_id)
            except Exception:
                LOGGER.warning("复核概览窗口状态失败: %s", window.title, exc_info=True)
                break
            if not exists:
                closed += 1
                LOGGER.info("已关闭概览窗口: %s", window.title)
                break
            if monotonic() >= deadline:
                LOGGER.warning("等待概览窗口关闭超时: %s", window.title)
                break
            sleep(SUMMARY_CLOSE_POLL_INTERVAL_SECONDS)
    return closed
