"""回放补录：在群文件抽屉里逐个打开 ``.mp4`` 回放并录制。

群文件面板在钉钉里是一个独立的 480x594 抽屉窗口（内容在 CEF 子窗口），
关闭聊天头部「文件夹」图标才出现；本模块按真实窗口树导航：

- 点击/滚动一律交给 ``x11`` 的最深子窗口 send_event 路径；
- 抽屉已存在时直接复用，否则依次尝试文件夹图标候选点；
- ``folders`` 支持多文件夹（空表示根列表），``days`` 按文件名日期过滤。

只通过注入的 ``x11_module``/``ocr``/``recorder`` 碰外部系统；测试用假实现即可
覆盖导航、去重、结束判定与失败续跑，不需要真实钉钉窗口，也不对用户窗口做写操作
（只点击、关闭本次自己打开的播放窗口；运行前已存在的同名回放窗口一律忽略）。
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta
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
DRAWER_TABS = ("文件", "图片及视频", "链接")
DRAWER_SIZE = (480, 594)
FOLDER_ICON_CANDIDATES = ((899, 66), (859, 66))
BACK_MARKERS = ("<", "＜", "‹", "←")
FILE_DATE_PATTERN = re.compile(r"(20\d{2})-?(\d{2})-?(\d{2})")
MP4_SUFFIX = ".mp4"
MP4_EXPECTED = r"\.mp4$"
PROGRESS_EXPECTED = r"\d+:\d+"
PROGRESS_PATTERN = re.compile(r"(\d{1,3}):(\d{2})\s*/\s*(\d{1,3}):(\d{2})")
GROUP_CLICK_SETTLE_SECONDS = 0.8
TAB_CLICK_SETTLE_SECONDS = 0.8
FOLDER_CLICK_SETTLE_SECONDS = 0.8
DRAWER_TIMEOUT_SECONDS = 5.0
DRAWER_POLL_INTERVAL_SECONDS = 0.5
PLAYBACK_WINDOW_TIMEOUT_SECONDS = 15.0
PLAYBACK_WINDOW_POLL_INTERVAL_SECONDS = 0.5
PLAYBACK_CLOSE_TIMEOUT_SECONDS = 5.0
PLAYBACK_CLOSE_POLL_INTERVAL_SECONDS = 0.2
PLAYBACK_PROGRESS_ROI_HEIGHT = 140
PLAYBACK_END_GRACE_SECONDS = 120
PLAYBACK_START_TIMEOUT_SECONDS = 3.0
PLAYBACK_START_MAX_SECONDS = 5
PLAYBACK_ACTION_SETTLE_SECONDS = 0.5
PLAYBACK_REPLAY_X_RATIO = 0.40
PLAYBACK_REPLAY_Y_RATIO = 0.927
PLAYBACK_PROGRESS_BAR_X_RATIO = 0.015
PLAYBACK_PROGRESS_BAR_Y_RATIO = 0.927
PLAYBACK_PROGRESS_BAR_OFFSET_PX = 30
PLAYBACK_MIN_RECORD_SECONDS = 10.0
PLAYBACK_MIN_RECORD_RATIO = 0.6
MEDIA_PROBE_TIMEOUT_SECONDS = 30
SCROLL_STEP_PIXELS = 480
SCROLL_SETTLE_SECONDS = 0.6
MAX_SCROLL_ROUNDS = 50

RESULT_DONE = "done"
RESULT_SKIPPED = "skipped"
RESULT_FAILED = "failed"


class BackfillError(RuntimeError):
    """回放补录流程错误。"""


class BackfillPageError(BackfillError):
    """页面导航失败：找不到群、抽屉、页签、文件夹或播放窗口。"""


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


def parse_file_date(file_name: str) -> date | None:
    """从文件名解析 ``YYYY-MM-DD`` 或 ``YYYYMMDD``；解析不出返回 None。"""
    match = FILE_DATE_PATTERN.search(file_name)
    if match is None:
        return None
    try:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None


@dataclass(frozen=True)
class PlaybackProgress:
    """播放器进度：``current`` / ``total`` 秒与 OCR 时间文本包围盒。"""

    current: int
    total: int
    box: tuple[int, int, int, int] | None = None


def _progress_from_match(
    match: re.Match[str],
    box: tuple[int, int, int, int] | None,
) -> PlaybackProgress:
    current = int(match.group(1)) * 60 + int(match.group(2))
    total = int(match.group(3)) * 60 + int(match.group(4))
    return PlaybackProgress(current, total, box)


def read_playback_progress(
    window: x11.WindowInfo,
    ocr: Any,
    x11_module: Any = x11,
) -> PlaybackProgress | None:
    """截图播放窗底部并识别 ``当前 / 总时长``；读不出返回 None。"""
    try:
        image = x11_module.capture(window)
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
        items = ocr.recognize(image, roi, [PROGRESS_EXPECTED])
    except Exception as error:  # OCR 失败同样按未读处理
        LOGGER.debug("播放进度 OCR 失败: %s", error)
        return None
    for item in items:
        match = PROGRESS_PATTERN.search(item.text)
        if match is not None:
            return _progress_from_match(match, item.box)
    text = " ".join(item.text for item in items)
    match = PROGRESS_PATTERN.search(text)
    if match is None:
        return None
    return _progress_from_match(match, None)


def probe_recording_duration(path: Path) -> float | None:
    """用 ffprobe 读取录制文件时长；失败返回 None（不视为录制失败）。"""
    ffprobe = shutil.which("ffprobe")
    if ffprobe is None:
        LOGGER.warning("未找到 ffprobe，无法读取录制时长: %s", path)
        return None
    try:
        result = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=MEDIA_PROBE_TIMEOUT_SECONDS,
            check=True,
        )
    except (OSError, subprocess.TimeoutExpired, subprocess.CalledProcessError) as error:
        LOGGER.warning("读取录制时长失败: %s: %s", path, error)
        return None
    try:
        return float(result.stdout.strip())
    except ValueError:
        LOGGER.warning("ffprobe 未返回有效时长: %s: %r", path, result.stdout)
        return None


@dataclass
class PlaybackEndDetector:
    """按 ``当前 / 总时长`` 判定回放结束。

    只有读到有效总时长、观察到播放推进后才能判定结束；``当前`` 达到总时长时
    还要求它不小于总时长的 50%，避免把播放器刚打开时的 ``00:00 / 00:00`` 或
    元数据加载前的噪声当成结束。idle 兜底只在观察到 ``当前 > 0`` 后生效。
    """

    window: x11.WindowInfo
    ocr: Any
    x11_module: Any = x11
    end_idle_seconds: int = 10
    capture_interval: float = 2.0
    total_grace_seconds: int = PLAYBACK_END_GRACE_SECONDS
    known_total: int | None = None
    monotonic: Callable[[], float] = time.monotonic
    _started: float = field(init=False, default=0.0)
    _next_scan: float = field(init=False, default=0.0)
    _last_text: str | None = field(init=False, default=None)
    _last_change: float = field(init=False, default=0.0)
    _total_seconds: int | None = field(init=False, default=None)
    _seen_positive: bool = field(init=False, default=False)
    _seen_progress: bool = field(init=False, default=False)
    _warned_unreadable: bool = field(init=False, default=False)

    def __post_init__(self) -> None:
        now = self.monotonic()
        self._started = now
        self._next_scan = now
        self._last_change = now
        if self.known_total is not None and self.known_total > 0:
            self._total_seconds = self.known_total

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

        progress = read_playback_progress(self.window, self.ocr, self.x11_module)
        if progress is None:
            if not self._seen_positive:
                return False
            if not self._warned_unreadable:
                self._warned_unreadable = True
                LOGGER.warning(
                    "无法读取播放进度，仅按 %s 秒无变化判定结束: %s",
                    self.end_idle_seconds,
                    self.window.title,
                )
            return now - self._last_change >= self.end_idle_seconds

        current, total = progress.current, progress.total
        if total <= 0:
            return False
        if self._total_seconds is None or total > self._total_seconds:
            self._total_seconds = total
        if current > 0:
            self._seen_positive = True
        if 0 < current < total:
            self._seen_progress = True
        text = f"{current}/{total}"
        if not self._seen_progress:
            self._last_text = text
            return False
        known_total = self._total_seconds or total
        if current >= total and current * 2 >= known_total:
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


class ReplayBackfill:
    """群文件抽屉里的回放批量补录。"""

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
        today: Callable[[], date] = date.today,
        playback_timeout: float = PLAYBACK_WINDOW_TIMEOUT_SECONDS,
        poll_interval: float = PLAYBACK_WINDOW_POLL_INTERVAL_SECONDS,
        probe_duration: Callable[[Path], float | None] | None = None,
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
        self._today = today
        self._playback_timeout = playback_timeout
        self._poll_interval = poll_interval
        self._probe_media_duration = probe_duration or probe_recording_duration
        self._pattern = (
            re.compile(config.name_pattern) if config.name_pattern else None
        )
        self._drawer: x11.WindowInfo | None = None
        self._warned_dates: set[str] = set()
        self._owned_playbacks: set[int] = set()

    # -- 主流程 -------------------------------------------------------------

    def run(self) -> list[ReplayResult]:
        results: list[ReplayResult] = []
        try:
            self._prepare_group()
            drawer = self._ensure_drawer()
            self._select_file_tab(drawer)
        except BackfillPageError:
            raise
        except Exception as error:
            raise BackfillPageError(f"进入回放文件抽屉失败: {error}") from error

        seen: set[str] = set()
        recorded = 0
        max_recordings = int(self._config.max_recordings_per_run or 0)
        folders = list(getattr(self._config, "folders", ())) or [""]
        try:
            for folder in folders:
                if max_recordings > 0 and recorded >= max_recordings:
                    break
                if folder:
                    self._enter_folder(drawer, folder)
                try:
                    recorded = self._scan_folder(
                        drawer,
                        results,
                        seen,
                        recorded,
                        max_recordings,
                    )
                finally:
                    if folder:
                        self._leave_folder(drawer)
                if max_recordings > 0 and recorded >= max_recordings:
                    break
        except BackfillPageError:
            if not results:
                raise
            LOGGER.exception("文件抽屉中途不可用，结束本轮并保留已处理结果")
        self._log_summary(results)
        return results

    def _scan_folder(
        self,
        drawer: x11.WindowInfo,
        results: list[ReplayResult],
        seen: set[str],
        recorded: int,
        max_recordings: int,
    ) -> int:
        scroll_rounds = 0
        while True:
            rows = self._read_rows(drawer)
            items = [item for item in rows if self._keep(item.file_name)]
            for item in items:
                if item.file_name in seen:
                    continue
                if max_recordings > 0 and recorded >= max_recordings:
                    return recorded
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
                return recorded
            scroll_rounds += 1
            if scroll_rounds > MAX_SCROLL_ROUNDS:
                LOGGER.warning("文件列表滚动次数超过上限，结束本轮补录")
                return recorded
            before = {item.file_name for item in rows}
            self._scroll(drawer)
            after = {item.file_name for item in self._read_rows(drawer)}
            if not after - before:
                return recorded

    # -- 页面导航 -----------------------------------------------------------

    def _capture_main(self):
        capture = getattr(self._session, "capture_main", None)
        if callable(capture):
            return capture()
        return self._x11.capture(self._window)

    def _list_windows(self) -> list[x11.WindowInfo]:
        try:
            return self._x11.list_dingtalk_windows(include_untitled=True)
        except TypeError:
            return self._x11.list_dingtalk_windows()

    def _prepare_group(self) -> None:
        self._x11.focus(self._window)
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
        conversation_roi = build_conversation_roi(
            anchor,
            items,
            image_width,
            image_height,
        )
        group = self._config.group
        items = self._ocr.recognize(image, conversation_roi, [re.escape(group)])
        target = find_target(items, group)
        if target is None:
            raise BackfillPageError(f"未找到目标群聊: {group}")
        x, y, width, height = target.box
        self._x11.click(self._window, x + width // 2, y + height // 2)
        LOGGER.info("已进入回放目标群: %s", group)
        self._sleep(GROUP_CLICK_SETTLE_SECONDS)

    def _ensure_drawer(self) -> x11.WindowInfo:
        drawer = self._find_drawer()
        if drawer is not None:
            self._drawer = drawer
            LOGGER.info("复用已打开的群文件抽屉: 0x%x", drawer.window_id)
            self._return_to_root(drawer)
            return drawer
        for x, y in FOLDER_ICON_CANDIDATES:
            LOGGER.info("尝试点击聊天头部文件夹图标: (%d, %d)", x, y)
            self._x11.click(self._window, x, y)
            drawer = self._wait_for_drawer()
            if drawer is not None:
                return drawer
        raise BackfillPageError("未找到群文件抽屉：点击聊天头部文件夹图标无效")

    def _wait_for_drawer(self) -> x11.WindowInfo | None:
        deadline = self._monotonic() + DRAWER_TIMEOUT_SECONDS
        while True:
            drawer = self._find_drawer()
            if drawer is not None:
                self._drawer = drawer
                LOGGER.info("已打开群文件抽屉: 0x%x", drawer.window_id)
                return drawer
            if self._monotonic() >= deadline:
                return None
            self._sleep(DRAWER_POLL_INTERVAL_SECONDS)

    def _find_drawer(self) -> x11.WindowInfo | None:
        for window in self._list_windows():
            if window.window_id == self._window.window_id:
                continue
            if (window.width, window.height) != DRAWER_SIZE:
                continue
            if not window.mapped:
                continue
            if self._drawer_ready(window):
                return window
        return None

    def _drawer_ready(self, window: x11.WindowInfo) -> bool:
        try:
            image = self._x11.capture(window)
        except Exception:
            LOGGER.debug("抽屉截图失败: 0x%x", window.window_id, exc_info=True)
            return False
        height, width = image.shape[:2]
        items = self._ocr.recognize(
            image,
            (0, 0, width, height),
            [re.escape(tab) for tab in DRAWER_TABS],
        )
        texts = [normalize_text(item.text) for item in items]
        return all(
            any(normalize_text(tab) in text for text in texts)
            for tab in DRAWER_TABS
        )

    def _select_file_tab(self, drawer: x11.WindowInfo) -> None:
        tab = self._find_text(drawer, FILE_TAB_TEXT)
        if tab is None:
            raise BackfillPageError(f"群文件抽屉里未找到「{FILE_TAB_TEXT}」页签")
        x, y, width, height = tab.box
        self._x11.click(drawer, x + width // 2, y + height // 2)
        self._sleep(TAB_CLICK_SETTLE_SECONDS)

    def _enter_folder(self, drawer: x11.WindowInfo, folder: str) -> None:
        item = self._find_text(drawer, folder, prefix=True)
        if item is None:
            raise BackfillPageError(f"未找到回放文件夹: {folder}")
        x, y, width, height = item.box
        self._x11.click(drawer, x + width // 2, y + height // 2)
        LOGGER.info("已打开回放文件夹: %s", folder)
        self._sleep(FOLDER_CLICK_SETTLE_SECONDS)

    def _back_item(self, drawer: x11.WindowInfo):
        image = self._x11.capture(drawer)
        height, width = image.shape[:2]
        # 抽屉顶部有公告时面包屑会被撑到列表上方（实测 y≈223），不能只看顶部 140px。
        items = self._ocr.recognize(image, (0, 0, width, height), [])
        back = [
            item
            for item in items
            if normalize_text(item.text).startswith(BACK_MARKERS)
        ]
        if not back:
            return None
        return min(back, key=lambda candidate: (candidate.box[1], candidate.box[0]))

    def _return_to_root(self, drawer: x11.WindowInfo) -> None:
        for _ in range(3):
            if self._back_item(drawer) is None:
                return
            self._leave_folder(drawer)
        LOGGER.warning("抽屉仍停留在子文件夹，按当前目录继续扫描")

    def _leave_folder(self, drawer: x11.WindowInfo) -> None:
        item = self._back_item(drawer)
        if item is not None:
            x, y, item_width, item_height = item.box
            self._x11.click(drawer, x + min(6, item_width // 2), y + item_height // 2)
        else:
            LOGGER.warning("未识别到返回面包屑，点击抽屉左上角返回")
            self._x11.click(drawer, 12, 36)
        self._sleep(FOLDER_CLICK_SETTLE_SECONDS)

    def _find_text(
        self,
        window: x11.WindowInfo,
        text: str,
        *,
        prefix: bool = False,
    ):
        image = self._x11.capture(window)
        height, width = image.shape[:2]
        items = self._ocr.recognize(image, (0, 0, width, height), [re.escape(text)])
        expected = normalize_text(text)
        exact = [item for item in items if normalize_text(item.text) == expected]
        candidates = exact or (
            [
                item
                for item in items
                if normalize_text(item.text).startswith(expected)
            ]
            if prefix
            else []
        )
        if not candidates:
            return None
        return min(candidates, key=lambda item: (item.box[1], item.box[0]))

    def _read_rows(self, drawer: x11.WindowInfo) -> list[ReplayItem]:
        """OCR 当前可见的全部 ``.mp4`` 行，不做日期/正则过滤。"""
        image = self._x11.capture(drawer)
        height, width = image.shape[:2]
        items = self._ocr.recognize(image, (0, 0, width, height), [MP4_EXPECTED])
        rows = []
        for item in items:
            file_name = item.text.strip()
            if not file_name.lower().endswith(MP4_SUFFIX):
                continue
            rows.append(
                ReplayItem(
                    group=self._config.group,
                    file_name=file_name,
                    title=file_name,
                    box=item.box,
                )
            )
        return sorted(rows, key=lambda item: (item.box[1], item.box[0]))

    def _keep(self, file_name: str) -> bool:
        if self._pattern is not None and self._pattern.search(file_name) is None:
            return False
        days = int(getattr(self._config, "days", 0) or 0)
        if days <= 0:
            return True
        cutoff = self._today() - timedelta(days=days)
        file_date = parse_file_date(file_name)
        if file_date is None:
            if file_name not in self._warned_dates:
                self._warned_dates.add(file_name)
                LOGGER.warning("无法从文件名解析日期，跳过: %s", file_name)
            return False
        if file_date < cutoff:
            LOGGER.debug("文件早于 %s 天窗口，跳过: %s", days, file_name)
            return False
        return True

    def _collect_items(
        self,
        drawer: x11.WindowInfo,
    ) -> list[ReplayItem]:
        return [
            item for item in self._read_rows(drawer) if self._keep(item.file_name)
        ]

    def _scroll(self, drawer: x11.WindowInfo) -> None:
        at = (drawer.width // 2, drawer.height // 2)
        self._x11.scroll(drawer, 0, SCROLL_STEP_PIXELS, at=at)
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
            playback, total_seconds = self._ensure_playback_start(item, playback)
            detector = PlaybackEndDetector(
                playback,
                self._ocr,
                x11_module=self._x11,
                end_idle_seconds=self._config.end_idle_seconds,
                known_total=total_seconds,
                monotonic=self._monotonic,
            )
            output = self._recorder.record(
                playback,
                item.group,
                stop=detector,
                output_stem=output_stem,
                output_path=final_path,
            )
            self._check_recorded_duration(output, total_seconds)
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
            if (
                playback is not None
                and playback.window_id in self._owned_playbacks
            ):
                self._close_playback(playback)

    def _ensure_playback_start(
        self,
        item: ReplayItem,
        playback: x11.WindowInfo,
    ) -> tuple[x11.WindowInfo, int]:
        """确认回放从开头附近播放；失败时关闭并重开一次，仍失败抛错。"""
        total = self._confirm_playback_start(playback)
        if total is not None:
            return playback, total
        LOGGER.warning("回放仍无法从开头播放，关闭后重新打开: %s", playback.title)
        self._close_playback(playback)
        playback = self._open_item(item)
        total = self._confirm_playback_start(playback)
        if total is not None:
            return playback, total
        self._close_playback(playback)
        raise BackfillError("无法确认回放起始位置")

    @staticmethod
    def _at_playback_start(progress: PlaybackProgress | None) -> bool:
        return (
            progress is not None
            and progress.total > 0
            and progress.current <= PLAYBACK_START_MAX_SECONDS
        )

    def _confirm_playback_start(
        self,
        playback: x11.WindowInfo,
    ) -> int | None:
        """确认当前播放窗口从开头播放；尝试一次恢复，仍不行返回 None。"""
        progress = self._wait_for_playback_progress(playback)
        if self._at_playback_start(progress):
            LOGGER.info(
                "回放起始位置确认: %d/%d 秒: %s",
                progress.current,
                progress.total,
                playback.title,
            )
            return progress.total
        if progress is None or progress.total <= 0:
            LOGGER.warning(
                "%s 秒内未读到有效总时长: %s",
                PLAYBACK_START_TIMEOUT_SECONDS,
                playback.title,
            )
            return None
        if progress.current > 0 and progress.current >= progress.total:
            LOGGER.warning(
                "回放停在结尾(%d/%d 秒)，点击播放按钮尝试重播: %s",
                progress.current,
                progress.total,
                playback.title,
            )
            self._replay_playback(playback, progress)
        else:
            LOGGER.warning(
                "回放未从开头播放(%d/%d 秒)，点击进度条左端: %s",
                progress.current,
                progress.total,
                playback.title,
            )
            self._seek_playback_start(playback, progress)
        progress = self._wait_for_playback_progress(playback)
        if self._at_playback_start(progress):
            LOGGER.info(
                "回放起始位置确认: %d/%d 秒: %s",
                progress.current,
                progress.total,
                playback.title,
            )
            return progress.total
        return None

    def _wait_for_playback_progress(
        self,
        playback: x11.WindowInfo,
    ) -> PlaybackProgress | None:
        deadline = self._monotonic() + PLAYBACK_START_TIMEOUT_SECONDS
        last: PlaybackProgress | None = None
        while True:
            progress = read_playback_progress(playback, self._ocr, self._x11)
            if progress is not None and progress.total > 0:
                return progress
            if progress is not None:
                last = progress
            if self._monotonic() >= deadline:
                return last
            self._sleep(self._poll_interval)

    def _replay_playback(
        self,
        playback: x11.WindowInfo,
        progress: PlaybackProgress,
    ) -> None:
        """点击播放器底部控制区中左区域的播放/重播按钮。"""
        x = round(playback.width * PLAYBACK_REPLAY_X_RATIO)
        if progress.box is not None:
            y = progress.box[1] + progress.box[3] // 2
        else:
            y = round(playback.height * PLAYBACK_REPLAY_Y_RATIO)
        x = min(max(x, 0), max(0, playback.width - 1))
        y = min(max(y, 0), max(0, playback.height - 1))
        LOGGER.info("点击播放/重播按钮: (%d, %d)", x, y)
        self._x11.click(playback, x, y)
        self._sleep(PLAYBACK_ACTION_SETTLE_SECONDS)

    def _seek_playback_start(
        self,
        playback: x11.WindowInfo,
        progress: PlaybackProgress | None,
    ) -> None:
        x = round(playback.width * PLAYBACK_PROGRESS_BAR_X_RATIO)
        if progress is not None and progress.box is not None:
            y = progress.box[1] - PLAYBACK_PROGRESS_BAR_OFFSET_PX
        else:
            y = round(playback.height * PLAYBACK_PROGRESS_BAR_Y_RATIO)
        x = min(max(x, 0), max(0, playback.width - 1))
        y = min(max(y, 0), max(0, playback.height - 1))
        LOGGER.info("点击进度条左端回到开头: (%d, %d)", x, y)
        self._x11.click(playback, x, y)
        self._sleep(PLAYBACK_ACTION_SETTLE_SECONDS)

    def _check_recorded_duration(
        self,
        output: Path,
        total_seconds: int | None,
    ) -> None:
        if total_seconds is None:
            LOGGER.warning("未能读取回放总时长，跳过录制时长完整性校验: %s", output)
            return
        duration = self._probe_media_duration(output)
        if duration is None:
            LOGGER.warning("无法读取录制文件时长，跳过完整性校验: %s", output)
            return
        minimum = max(
            PLAYBACK_MIN_RECORD_SECONDS,
            total_seconds * PLAYBACK_MIN_RECORD_RATIO,
        )
        if duration < minimum:
            raise BackfillError(
                f"录制时长不足: {duration:.1f}s < {minimum:.1f}s"
                f"（回放总时长 {total_seconds}s）"
            )

    def _open_item(self, item: ReplayItem) -> x11.WindowInfo:
        for window in self._list_windows():
            if window.window_id == self._window.window_id:
                continue
            if self._drawer is not None and window.window_id == self._drawer.window_id:
                continue
            if window.window_id not in self._owned_playbacks:
                continue
            if window.title.strip().lower() == item.file_name.lower():
                LOGGER.info("复用本次已打开的回放播放窗口: %s", window.title)
                return window
        if self._drawer is None:
            raise BackfillPageError("群文件抽屉不可用")
        fresh = self._find_item(item.file_name)
        if fresh is None:
            raise BackfillPageError(f"文件不在可见列表: {item.file_name}")
        before = {
            window.window_id for window in self._x11.list_dingtalk_windows()
        }
        x, y, width, height = fresh.box
        self._x11.click(self._drawer, x + width // 2, y + height // 2)
        deadline = self._monotonic() + self._playback_timeout
        while self._monotonic() < deadline:
            for window in self._x11.list_dingtalk_windows():
                if window.window_id in before:
                    continue
                if window.window_id == self._window.window_id:
                    continue
                if window.title.strip().lower().endswith(MP4_SUFFIX):
                    LOGGER.info("已打开回放播放窗口: %s", window.title)
                    self._owned_playbacks.add(window.window_id)
                    return window
            self._sleep(self._poll_interval)
        raise BackfillPageError(f"等待回放播放窗口超时: {item.file_name}")

    def _find_item(self, file_name: str) -> ReplayItem | None:
        if self._drawer is None:
            return None
        for candidate in self._collect_items(self._drawer):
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
        finally:
            self._owned_playbacks.discard(playback.window_id)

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
