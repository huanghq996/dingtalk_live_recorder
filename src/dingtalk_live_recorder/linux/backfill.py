"""回放补录：在群文件面板里逐个打开 ``.mp4`` 回放并录制。

只通过注入的 ``x11_module``/``ocr``/``recorder`` 碰外部系统；测试用假实现即可
覆盖导航、去重、结束判定与失败续跑，不需要真实钉钉窗口，也不对用户窗口做写操作
（只关闭自己点开的播放窗口）。
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import x11
from .recorder import part_path_for, plan_output_path
from .ui import (
    build_conversation_roi,
    find_anchor_pair,
    find_target,
    normalize_text,
)

LOGGER = logging.getLogger(__name__)

FILE_TAB_TEXT = "文件"
MP4_SUFFIX = ".mp4"
MP4_EXPECTED = r"\.mp4$"
PROGRESS_EXPECTED = r"\d+:\d+"
PROGRESS_PATTERN = re.compile(r"(\d{1,3}):(\d{2})\s*/\s*(\d{1,3}):(\d{2})")
GROUP_CLICK_SETTLE_SECONDS = 0.8
TAB_CLICK_SETTLE_SECONDS = 0.8
FOLDER_CLICK_SETTLE_SECONDS = 0.8
PLAYBACK_WINDOW_TIMEOUT_SECONDS = 15.0
PLAYBACK_WINDOW_POLL_INTERVAL_SECONDS = 0.5
PLAYBACK_CLOSE_TIMEOUT_SECONDS = 5.0
PLAYBACK_CLOSE_POLL_INTERVAL_SECONDS = 0.2
PLAYBACK_PROGRESS_ROI_HEIGHT = 140
PLAYBACK_END_GRACE_SECONDS = 120
SCROLL_STEP_PIXELS = 480
SCROLL_SETTLE_SECONDS = 0.6
MAX_SCROLL_ROUNDS = 50

RESULT_DONE = "done"
RESULT_SKIPPED = "skipped"
RESULT_FAILED = "failed"


class BackfillError(RuntimeError):
    """回放补录流程错误。"""


class BackfillPageError(BackfillError):
    """页面导航失败：找不到群、页签、文件夹或播放窗口。"""


@dataclass(frozen=True)
class ReplayItem:
    group: str
    file_name: str
    title: str
    box: tuple[int, int, int, int] = (0, 0, 0, 0)


@dataclass(frozen=True)
class ReplayResult:
    group: str
    file_name: str
    status: str
    output: Path | None = None
    error: str = ""


@dataclass
class PlaybackEndDetector:
    """按播放器 ``当前 / 总时长`` 判定回放结束；读不出时只按 idle 判定。"""

    window: x11.WindowInfo
    ocr: Any
    x11_module: Any = x11
    end_idle_seconds: int = 10
    capture_interval: float = 2.0
    total_grace_seconds: int = PLAYBACK_END_GRACE_SECONDS
    monotonic: Callable[[], float] = time.monotonic
    _started: float = field(init=False, default=0.0)
    _next_scan: float = field(init=False, default=0.0)
    _last_text: str | None = field(init=False, default=None)
    _last_change: float = field(init=False, default=0.0)
    _total_seconds: int | None = field(init=False, default=None)
    _warned_unreadable: bool = field(init=False, default=False)

    def __post_init__(self) -> None:
        now = self.monotonic()
        self._started = now
        self._next_scan = now
        self._last_change = now

    @property
    def total_seconds(self) -> int | None:
        return self._total_seconds

    def __call__(self) -> bool:
        now = self.monotonic()
        if (
            self._total_seconds is not None
            and now - self._started >= self._total_seconds + self.total_grace_seconds
        ):
            LOGGER.info("回放超过总时长 + 硬超时，停止录制: %s", self.window.title)
            return True
        if now < self._next_scan:
            return False
        self._next_scan = now + self.capture_interval

        progress = self._read_progress()
        if progress is None:
            if not self._warned_unreadable:
                self._warned_unreadable = True
                LOGGER.warning(
                    "无法读取播放进度，仅按 %s 秒无变化判定结束: %s",
                    self.end_idle_seconds,
                    self.window.title,
                )
            return now - self._last_change >= self.end_idle_seconds

        current, total = progress
        text = f"{current}/{total}"
        if total > 0 and self._total_seconds is None:
            self._total_seconds = total
        if current >= total:
            LOGGER.info("播放进度到达总时长，停止录制: %s", text)
            return True
        if text != self._last_text:
            self._last_text = text
            self._last_change = now
        elif now - self._last_change >= self.end_idle_seconds:
            LOGGER.info(
                "播放进度连续 %s 秒无变化(%s)，停止录制",
                self.end_idle_seconds,
                text,
            )
            return True
        return False

    def _read_progress(self) -> tuple[int, int] | None:
        try:
            image = self.x11_module.capture(self.window)
        except Exception as error:  # 截图偶发失败按未读处理
            LOGGER.debug("播放窗口截图失败: %s", error)
            return None
        height, width = image.shape[:2]
        roi = (
            0,
            max(0, height - PLAYBACK_PROGRESS_ROI_HEIGHT),
            width,
            min(height, PLAYBACK_PROGRESS_ROI_HEIGHT),
        )
        try:
            items = self.ocr.recognize(image, roi, [PROGRESS_EXPECTED])
        except Exception as error:  # OCR 失败同样降级为 idle 判定
            LOGGER.debug("播放进度 OCR 失败: %s", error)
            return None
        text = " ".join(item.text for item in items)
        match = PROGRESS_PATTERN.search(text)
        if match is None:
            return None
        current = int(match.group(1)) * 60 + int(match.group(2))
        total = int(match.group(3)) * 60 + int(match.group(4))
        return current, total


class ReplayBackfill:
    """群文件面板里的回放批量补录。"""

    def __init__(
        self,
        session: Any,
        recorder: Any,
        state: Any,
        config: Any,
        output_dir: Path,
        *,
        x11_module: Any = x11,
        ocr: Any | None = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        playback_timeout: float = PLAYBACK_WINDOW_TIMEOUT_SECONDS,
        poll_interval: float = PLAYBACK_WINDOW_POLL_INTERVAL_SECONDS,
    ) -> None:
        self._session = session
        self._window: x11.WindowInfo = session.window
        self._recorder = recorder
        self._state = state
        self._config = config
        self._output_dir = Path(output_dir)
        self._x11 = x11_module
        self._ocr = ocr if ocr is not None else getattr(session, "ocr", None)
        if self._ocr is None:
            raise BackfillError("回放补录缺少 OCR 实例")
        self._sleep = sleep
        self._monotonic = monotonic
        self._playback_timeout = playback_timeout
        self._poll_interval = poll_interval
        self._pattern = (
            re.compile(config.name_pattern) if config.name_pattern else None
        )

    # -- 主流程 -------------------------------------------------------------

    def run(self) -> list[ReplayResult]:
        results: list[ReplayResult] = []
        try:
            panel_roi = self._prepare_file_panel()
        except BackfillPageError:
            raise
        except Exception as error:
            raise BackfillPageError(f"进入回放文件面板失败: {error}") from error

        seen: set[str] = set()
        recorded = 0
        scroll_rounds = 0
        max_recordings = int(self._config.max_recordings_per_run or 0)
        try:
            while True:
                items = self._collect_items(panel_roi)
                pending = [item for item in items if item.file_name not in seen]
                if not pending:
                    break
                for item in pending:
                    if max_recordings > 0 and recorded >= max_recordings:
                        self._log_summary(results)
                        return results
                    seen.add(item.file_name)
                    key = self._state.key(item.group, item.file_name)
                    if self._state.is_done(key):
                        LOGGER.info("回放已录制，跳过: %s", item.file_name)
                        entry = self._state.entry(key) or {}
                        output_text = entry.get("output")
                        results.append(
                            ReplayResult(
                                item.group,
                                item.file_name,
                                RESULT_SKIPPED,
                                output=Path(output_text) if output_text else None,
                            )
                        )
                        continue
                    recorded += 1
                    results.append(self._process(item, key))
                if max_recordings > 0 and recorded >= max_recordings:
                    break
                scroll_rounds += 1
                if scroll_rounds > MAX_SCROLL_ROUNDS:
                    LOGGER.warning("文件列表滚动次数超过上限，结束本轮补录")
                    break
                self._scroll(panel_roi)
        except BackfillPageError:
            if not results:
                raise
            LOGGER.exception("文件面板中途不可用，结束本轮并保留已处理结果")
        self._log_summary(results)
        return results

    # -- 页面导航 -----------------------------------------------------------

    def _capture_main(self):
        return self._x11.capture(self._window)

    def _conversation_roi(self) -> tuple[int, int, int, int]:
        image = self._capture_main()
        image_height, image_width = image.shape[:2]
        anchor_roi = (
            0,
            0,
            min(image_width, max(500, image_width // 2)),
            min(image_height, max(180, image_height // 3)),
        )
        items = self._ocr.recognize(image, anchor_roi, [])
        anchor = find_anchor_pair(items, image_width, image_height)
        return build_conversation_roi(anchor, items, image_width, image_height)

    def _panel_roi(
        self,
        conversation_roi: tuple[int, int, int, int],
        image_width: int,
    ) -> tuple[int, int, int, int]:
        left = conversation_roi[0] + conversation_roi[2]
        if left >= image_width:
            raise BackfillPageError("会话主面板区域无效")
        image_height = self._capture_main().shape[0]
        return left, 0, image_width - left, image_height

    def _prepare_file_panel(self) -> tuple[int, int, int, int]:
        self._x11.focus(self._window)
        conversation_roi = self._conversation_roi()
        image = self._capture_main()
        image_height, image_width = image.shape[:2]
        group = self._config.group
        items = self._ocr.recognize(image, conversation_roi, [re.escape(group)])
        target = find_target(items, group)
        if target is None:
            raise BackfillPageError(f"未找到目标群聊: {group}")
        x, y, width, height = target.box
        self._x11.click(self._window, x + width // 2, y + height // 2)
        LOGGER.info("已进入回放目标群: %s", group)
        self._sleep(GROUP_CLICK_SETTLE_SECONDS)

        panel_roi = self._panel_roi(conversation_roi, image_width)
        tab = self._find_text(panel_roi, FILE_TAB_TEXT, prefix=True)
        if tab is None:
            raise BackfillPageError(f"未找到「{FILE_TAB_TEXT}」页签")
        x, y, width, height = tab.box
        self._x11.click(self._window, x + width // 2, y + height // 2)
        self._sleep(TAB_CLICK_SETTLE_SECONDS)

        folder = self._config.folder
        if folder:
            folder_item = self._find_text(panel_roi, folder, prefix=True)
            if folder_item is None:
                raise BackfillPageError(f"未找到回放文件夹: {folder}")
            x, y, width, height = folder_item.box
            self._x11.click(self._window, x + width // 2, y + height // 2)
            LOGGER.info("已打开回放文件夹: %s", folder)
            self._sleep(FOLDER_CLICK_SETTLE_SECONDS)
        return panel_roi

    def _find_text(
        self,
        roi: tuple[int, int, int, int],
        text: str,
        *,
        prefix: bool = False,
    ):
        image = self._capture_main()
        items = self._ocr.recognize(image, roi, [re.escape(text)])
        expected = normalize_text(text)
        candidates = [
            item
            for item in items
            if (
                normalize_text(item.text).startswith(expected)
                if prefix
                else normalize_text(item.text) == expected
            )
        ]
        if not candidates:
            return None
        return min(candidates, key=lambda item: (item.box[1], item.box[0]))

    def _collect_items(
        self,
        roi: tuple[int, int, int, int],
    ) -> list[ReplayItem]:
        image = self._capture_main()
        items = self._ocr.recognize(image, roi, [MP4_EXPECTED])
        collected: list[ReplayItem] = []
        for item in items:
            file_name = item.text.strip()
            if not file_name.lower().endswith(MP4_SUFFIX):
                continue
            if self._pattern is not None and self._pattern.search(file_name) is None:
                continue
            collected.append(
                ReplayItem(
                    group=self._config.group,
                    file_name=file_name,
                    title=file_name,
                    box=item.box,
                )
            )
        return sorted(collected, key=lambda item: (item.box[1], item.box[0]))

    def _scroll(self, roi: tuple[int, int, int, int]) -> None:
        at = (roi[0] + roi[2] // 2, roi[1] + roi[3] // 2)
        self._x11.scroll(self._window, 0, SCROLL_STEP_PIXELS, at=at)
        self._sleep(SCROLL_SETTLE_SECONDS)

    # -- 单条补录 -----------------------------------------------------------

    def _process(self, item: ReplayItem, key: str) -> ReplayResult:
        self._state.clean_partials(key)
        stem = Path(item.file_name).stem
        output_stem = f"{item.group}_回放_{stem}"
        final_path = plan_output_path(self._output_dir, output_stem)
        self._state.mark(
            key,
            "recording",
            output=final_path,
            part=part_path_for(final_path),
        )
        playback: x11.WindowInfo | None = None
        try:
            playback = self._open_item(item)
            detector = PlaybackEndDetector(
                playback,
                self._ocr,
                x11_module=self._x11,
                end_idle_seconds=self._config.end_idle_seconds,
                monotonic=self._monotonic,
            )
            output = self._recorder.record(
                playback,
                item.group,
                stop=detector,
                output_stem=output_stem,
                output_path=final_path,
            )
            self._state.mark(key, "done", output=output)
            LOGGER.info("回放补录完成: %s -> %s", item.file_name, output)
            return ReplayResult(item.group, item.file_name, RESULT_DONE, output=output)
        except Exception as error:
            LOGGER.exception("回放补录失败: %s", item.file_name)
            self._state.mark(key, "failed", error=str(error))
            return ReplayResult(
                item.group,
                item.file_name,
                RESULT_FAILED,
                error=str(error),
            )
        finally:
            if playback is not None:
                self._close_playback(playback)

    def _open_item(self, item: ReplayItem) -> x11.WindowInfo:
        fresh = self._find_item(item.file_name)
        if fresh is None:
            raise BackfillPageError(f"文件不在可见列表: {item.file_name}")
        before = {
            window.window_id for window in self._x11.list_dingtalk_windows()
        }
        x, y, width, height = fresh.box
        self._x11.click(self._window, x + width // 2, y + height // 2)
        deadline = self._monotonic() + self._playback_timeout
        while self._monotonic() < deadline:
            for window in self._x11.list_dingtalk_windows():
                if window.window_id in before:
                    continue
                if window.window_id == self._window.window_id:
                    continue
                if window.title.strip().lower().endswith(MP4_SUFFIX):
                    LOGGER.info("已打开回放播放窗口: %s", window.title)
                    return window
            self._sleep(self._poll_interval)
        raise BackfillPageError(f"等待回放播放窗口超时: {item.file_name}")

    def _find_item(self, file_name: str) -> ReplayItem | None:
        # 点击前重新截屏，避免使用过期坐标；面板区域按当前会话布局重算。
        conversation_roi = self._conversation_roi()
        image_width = self._capture_main().shape[1]
        panel_roi = self._panel_roi(conversation_roi, image_width)
        for candidate in self._collect_items(panel_roi):
            if candidate.file_name == file_name:
                return candidate
        return None

    def _close_playback(self, playback: x11.WindowInfo) -> None:
        try:
            if not self._x11.window_exists(playback.window_id):
                return
            if not self._x11.close_window(playback):
                LOGGER.warning(
                    "播放窗口不支持关闭协议，保持原样: %s", playback.title
                )
                return
            deadline = self._monotonic() + PLAYBACK_CLOSE_TIMEOUT_SECONDS
            while self._x11.window_exists(playback.window_id):
                if self._monotonic() >= deadline:
                    LOGGER.warning("等待播放窗口关闭超时: %s", playback.title)
                    return
                self._sleep(PLAYBACK_CLOSE_POLL_INTERVAL_SECONDS)
        except Exception:
            LOGGER.warning("关闭播放窗口失败: %s", playback.title, exc_info=True)

    # -- 汇总 ---------------------------------------------------------------

    def _log_summary(self, results: list[ReplayResult]) -> None:
        done = [item for item in results if item.status == RESULT_DONE]
        skipped = [item for item in results if item.status == RESULT_SKIPPED]
        failed = [item for item in results if item.status == RESULT_FAILED]
        LOGGER.info(
            "回放补录汇总: 成功=%d, 跳过=%d, 失败=%d",
            len(done),
            len(skipped),
            len(failed),
        )
        for item in results:
            LOGGER.info(
                "  [%s] %s%s",
                item.status,
                item.file_name,
                f" ({item.error})" if item.error else "",
            )
