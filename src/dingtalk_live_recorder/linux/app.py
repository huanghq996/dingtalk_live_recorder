"""Linux 入口：监控扫描循环、直播录制互斥调用与进程退出码。

录制器在 issue 04 里提供；此处按需延迟导入，测试注入假实现。
"""

from __future__ import annotations

import logging
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..config import AppConfig, ConfigError, load_config
from ..logging_setup import (
    RuntimeDirectoryError,
    configure_logging,
    create_runtime_directories,
)
from . import x11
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


def run_linux_monitor(
    config: AppConfig,
    session,
    recorder,
    *,
    sleep: Callable[[float], None] = time.sleep,
    max_scans: int | None = None,
    close_summary: Callable[[], int | None] = close_summary_windows,
) -> None:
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


def run_linux_application(
    config_path: Path = CONFIG_PATH,
    *,
    session_factory: Callable[[Any], Any] | None = None,
    recorder_factory: Callable[..., Any] | None = None,
) -> int:
    try:
        config = load_config(config_path)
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
        "服务启动: output_dir=%s, log_dir=%s, log_retention_days=%s, "
        "scan_interval_seconds=%s, display=%r, audio_source=%r",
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
        run_linux_monitor(config, session, recorder)
    except (LinuxStartupError, x11.WindowNotFound):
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


def main() -> None:
    raise SystemExit(run_linux_application())
