"""Linux 入口：监控扫描循环、直播录制互斥调用与进程退出码。

录制器在 issue 04 里提供；此处按需延迟导入，测试注入假实现。
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

from ..config import AppConfig, ConfigError, load_config
from ..logging_setup import (
    RuntimeDirectoryError,
    configure_logging,
    create_runtime_directories,
)
from . import x11
from .desktop import MainWindowUnavailableError
from .session import (
    AllGroupsUnrecognizedError,
    LinuxDingTalkSession,
    LinuxStartupError,
    close_summary_windows,
)
from .ui import ConversationListNotFoundError

LOGGER = logging.getLogger(__name__)
PROJECT_ROOT = Path(__file__).resolve().parents[3]
CONFIG_PATH = PROJECT_ROOT / "config.yaml"
EXIT_UNEXPECTED_ERROR = 1
EXIT_CONFIGURATION_ERROR = 2
EXIT_DINGTALK_WINDOW_ERROR = 3
EXIT_GROUPS_UNRECOGNIZED = 4
MODE_MONITOR = "monitor"
MODE_BACKFILL = "backfill"
MODES = frozenset({MODE_MONITOR, MODE_BACKFILL})


def run_linux_monitor(
    config: AppConfig,
    session,
    recorder,
    *,
    sleep: Callable[[float], None] = time.sleep,
    max_scans: int | None = None,
    close_summary: Callable[[], int | None] | None = None,
) -> None:
    if close_summary is None:
        main_window = getattr(session, "window", None)
        exclude_window_ids = (
            (main_window.window_id,) if main_window is not None else ()
        )
        close_summary = partial(
            close_summary_windows, exclude_window_ids=exclude_window_ids
        )
    scan_count = 0
    while True:
        LOGGER.info(
            "开始扫描群聊直播，优先级=%s, interval=%ss",
            list(config.target_groups),
            config.scan_interval_seconds,
        )
        scan_count += 1
        try:
            live_window = session.scan(config.target_groups)
        except ConversationListNotFoundError as error:
            LOGGER.warning(
                "未定位钉钉会话列表，本轮扫描结束并将在下个周期重试: %s",
                error,
            )
            live_window = None
        except TimeoutError as error:
            LOGGER.warning(
                "进入直播窗口超时，本轮扫描结束并将在下个周期重试: %s",
                error,
            )
            live_window = None
        if live_window is not None:
            LOGGER.info(
                "暂停定时扫描并开始录制: group=%s, window_id=0x%x",
                live_window.group_name,
                live_window.window_id,
            )
            try:
                recorder.record(live_window.window, live_window.group_name)
            except Exception:
                LOGGER.exception(
                    "录制失败，清理窗口后继续扫描: group=%s",
                    live_window.group_name,
                )
            finally:
                close_summary()
            LOGGER.info("录制结束，恢复定时扫描: group=%s", live_window.group_name)
        if max_scans is not None and scan_count >= max_scans:
            return
        sleep(config.scan_interval_seconds)


def _default_recorder_factory(
    output_dir: Path,
    video_encoder: str,
    audio_source: str,
):
    from .recorder import LinuxLiveRecorder

    return LinuxLiveRecorder(output_dir, video_encoder, audio_source)


def _run_backfill(
    config: AppConfig,
    session: Any,
    recorder: Any,
    backfill_factory: Callable[..., Any] | None,
) -> int:
    from .backfill import BackfillPageError, ReplayBackfill
    from .state import BackfillState

    state = BackfillState(config.output_dir)
    factory = backfill_factory or ReplayBackfill
    backfill = factory(
        session,
        recorder,
        state,
        config.linux.replay,
        config.output_dir,
    )
    try:
        results = backfill.run()
    except BackfillPageError as error:
        LOGGER.error("回放补录页面错误，未处理任何条目: %s", error)
        return EXIT_UNEXPECTED_ERROR
    LOGGER.info("回放补录结束: 共处理 %d 条", len(results))
    return 0


def run_linux_application(
    config_path: Path = CONFIG_PATH,
    *,
    mode: str = MODE_MONITOR,
    session_factory: Callable[[Any], Any] | None = None,
    recorder_factory: Callable[..., Any] | None = None,
    backfill_factory: Callable[..., Any] | None = None,
) -> int:
    if mode not in MODES:
        print(f"启动失败: 未知模式 {mode!r}", file=sys.stderr)
        return EXIT_CONFIGURATION_ERROR
    try:
        config = load_config(config_path)
        if mode == MODE_BACKFILL and not config.linux.replay.enabled:
            raise ConfigError("--backfill 需要启用 linux.replay 并配置 replay.group")
        create_runtime_directories(config.output_dir, config.log_dir)
    except (ConfigError, RuntimeDirectoryError) as error:
        print(f"启动失败: {error}", file=sys.stderr)
        return EXIT_CONFIGURATION_ERROR

    try:
        configure_logging(config.log_dir, config.log_retention_days)
    except OSError as error:
        print(f"启动失败: 初始化日志失败: {error}", file=sys.stderr)
        return EXIT_CONFIGURATION_ERROR

    LOGGER.info(
        "服务启动: mode=%s, output_dir=%s, log_dir=%s, log_retention_days=%s, "
        "scan_interval_seconds=%s, display=%r, audio_source=%r",
        mode,
        config.output_dir,
        config.log_dir,
        config.log_retention_days,
        config.scan_interval_seconds,
        config.linux.display,
        config.linux.audio_source,
    )
    session = None
    try:
        session = (session_factory or LinuxDingTalkSession.open)(config.linux)
        recorder = (recorder_factory or _default_recorder_factory)(
            config.output_dir,
            config.video_encoder,
            config.linux.audio_source,
        )
        if mode == MODE_BACKFILL:
            return _run_backfill(config, session, recorder, backfill_factory)
        run_linux_monitor(config, session, recorder)
    except (LinuxStartupError, x11.WindowNotFound, MainWindowUnavailableError):
        LOGGER.exception("钉钉窗口不可用")
        return EXIT_DINGTALK_WINDOW_ERROR
    except AllGroupsUnrecognizedError:
        LOGGER.exception("配置的群聊全部无法识别，服务退出")
        return EXIT_GROUPS_UNRECOGNIZED
    except KeyboardInterrupt:
        LOGGER.info("收到 Ctrl+C，服务停止")
        return 0
    except Exception:
        LOGGER.exception("服务异常退出")
        return EXIT_UNEXPECTED_ERROR
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:
                LOGGER.exception("关闭钉钉自动化会话失败")
    return 0


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="dingtalk-live-recorder",
        description=(
            "钉钉直播监控录制与回放补录（Linux 原生 X11/XWayland 实现）。"
            "默认 monitor 模式：按 target_groups 优先级扫描并录制直播。"
        ),
        epilog=(
            "模式：monitor（默认，监控群聊直播并录制）\n"
            "      --backfill（历史回放批量补录，需要启用 linux.replay）\n"
            "退出码：0 正常停止或 Ctrl+C；1 未预期运行错误；"
            "2 配置或目录错误；3 钉钉窗口/OCR 初始化失败；"
            "4 target_groups 中所有群聊均无法识别。"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--backfill",
        action="store_true",
        help="执行历史回放批量补录（需要启用 linux.replay）",
    )
    args = parser.parse_args(argv)
    mode = MODE_BACKFILL if args.backfill else MODE_MONITOR
    raise SystemExit(run_linux_application(mode=mode))
