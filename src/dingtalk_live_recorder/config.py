from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

DEFAULT_OUTPUT_DIRECTORY = "recordings"
DEFAULT_LOG_DIRECTORY = "logs"
DEFAULT_LOG_RETENTION_DAYS = 30
DEFAULT_VIDEO_ENCODER = "auto"
SUPPORTED_VIDEO_ENCODERS = frozenset({"auto", "libx264", "h264_nvenc"})
DEFAULT_SCAN_INTERVAL_SECONDS = 15
DEFAULT_LINUX_AUDIO_SOURCE = "auto"
DEFAULT_REPLAY_MAX_RECORDINGS_PER_RUN = 0
DEFAULT_REPLAY_END_IDLE_SECONDS = 10
MIN_REPLAY_END_IDLE_SECONDS = 3


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class ReplayConfig:
    enabled: bool = False
    group: str = ""
    folders: tuple[str, ...] = ()
    name_pattern: str = ""
    max_recordings_per_run: int = DEFAULT_REPLAY_MAX_RECORDINGS_PER_RUN
    end_idle_seconds: int = DEFAULT_REPLAY_END_IDLE_SECONDS
    days: int = 0


@dataclass(frozen=True)
class LinuxConfig:
    display: str = ""
    audio_source: str = DEFAULT_LINUX_AUDIO_SOURCE
    replay: ReplayConfig = field(default_factory=ReplayConfig)


@dataclass(frozen=True)
class AppConfig:
    output_dir: Path
    target_groups: tuple[str, ...]
    log_dir: Path
    log_retention_days: int
    video_encoder: str = DEFAULT_VIDEO_ENCODER
    scan_interval_seconds: int = DEFAULT_SCAN_INTERVAL_SECONDS
    linux: LinuxConfig = field(default_factory=LinuxConfig)


def _parse_replay_config(raw: Any, target_groups: tuple[str, ...]) -> ReplayConfig:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ConfigError("linux.replay 必须是映射")

    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ConfigError("linux.replay.enabled 必须是布尔值")
    group = raw.get("group", "")
    if not isinstance(group, str):
        raise ConfigError("linux.replay.group 必须是字符串")
    folder_raw = raw.get("folder", "")
    if not isinstance(folder_raw, str):
        raise ConfigError("linux.replay.folder 必须是字符串")
    folder = folder_raw.strip()
    folders_raw = raw.get("folders", [])
    if not isinstance(folders_raw, list):
        raise ConfigError("linux.replay.folders 必须是字符串列表")
    folders = []
    for item in folders_raw:
        if not isinstance(item, str) or not item.strip():
            raise ConfigError("linux.replay.folders 每项必须是非空字符串")
        folders.append(item.strip())
    if not folders and folder:
        folders = [folder]
    name_pattern = raw.get("name_pattern", "")
    if not isinstance(name_pattern, str):
        raise ConfigError("linux.replay.name_pattern 必须是字符串")
    if name_pattern:
        try:
            re.compile(name_pattern)
        except re.error as error:
            raise ConfigError(
                f"linux.replay.name_pattern 不是合法的正则表达式: {error}"
            ) from error
    max_recordings = raw.get("max_recordings_per_run", DEFAULT_REPLAY_MAX_RECORDINGS_PER_RUN)
    if isinstance(max_recordings, bool) or not isinstance(max_recordings, int):
        raise ConfigError("linux.replay.max_recordings_per_run 必须是整数")
    end_idle_seconds = raw.get("end_idle_seconds", DEFAULT_REPLAY_END_IDLE_SECONDS)
    if isinstance(end_idle_seconds, bool) or not isinstance(end_idle_seconds, int):
        raise ConfigError("linux.replay.end_idle_seconds 必须是整数")
    days = raw.get("days", 0)
    if isinstance(days, bool) or not isinstance(days, int):
        raise ConfigError("linux.replay.days 必须是整数")
    if days < 0:
        raise ConfigError("linux.replay.days 不能为负数")

    normalized_group = group.strip()
    if enabled:
        if not normalized_group:
            raise ConfigError("linux.replay.group 在启用回放补录时必须填写")
        if normalized_group not in target_groups:
            raise ConfigError(
                f"linux.replay.group 必须在 target_groups 中: {normalized_group}"
            )
        if max_recordings < 0:
            raise ConfigError("linux.replay.max_recordings_per_run 不能为负数")
        if end_idle_seconds < MIN_REPLAY_END_IDLE_SECONDS:
            raise ConfigError(
                f"linux.replay.end_idle_seconds 必须不小于 {MIN_REPLAY_END_IDLE_SECONDS}"
            )
    return ReplayConfig(
        enabled=enabled,
        group=normalized_group,
        folders=tuple(folders),
        name_pattern=name_pattern,
        max_recordings_per_run=max_recordings,
        end_idle_seconds=end_idle_seconds,
        days=days,
    )


def _parse_linux_config(raw: Any, target_groups: tuple[str, ...]) -> LinuxConfig:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ConfigError("linux 必须是映射")

    display = raw.get("display", "")
    if not isinstance(display, str):
        raise ConfigError("linux.display 必须是字符串")
    audio_source = raw.get("audio_source", DEFAULT_LINUX_AUDIO_SOURCE)
    if not isinstance(audio_source, str) or not audio_source.strip():
        raise ConfigError("linux.audio_source 不能为空")
    return LinuxConfig(
        display=display.strip(),
        audio_source=audio_source.strip(),
        replay=_parse_replay_config(raw.get("replay"), target_groups),
    )


def _resolve_directory(base_dir: Path, value: Any, default: str, field: str) -> Path:
    selected = default if value is None or value == "" else value
    if not isinstance(selected, str):
        raise ConfigError(f"{field} 必须是字符串路径")
    path = Path(selected).expanduser()
    return (base_dir / path).resolve() if not path.is_absolute() else path.resolve()


def load_config(path: Path) -> AppConfig:
    config_path = path.resolve()
    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise ConfigError(f"配置文件不存在: {config_path}") from error
    except (OSError, yaml.YAMLError) as error:
        raise ConfigError(f"读取配置文件失败: {config_path}: {error}") from error

    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ConfigError("config.yaml 顶层必须是映射")

    groups = raw.get("target_groups")
    if not isinstance(groups, list) or not groups:
        raise ConfigError("target_groups 必须是非空字符串列表")
    if any(not isinstance(group, str) or not group.strip() for group in groups):
        raise ConfigError("target_groups 必须是非空字符串列表")
    normalized_groups = tuple(group.strip() for group in groups)

    log_config = raw.get("log") or {}
    if not isinstance(log_config, dict):
        raise ConfigError("log 必须是映射")
    retention_days = log_config.get("retention_days", DEFAULT_LOG_RETENTION_DAYS)
    if isinstance(retention_days, bool) or not isinstance(retention_days, int) or retention_days < 1:
        raise ConfigError("log.retention_days 必须是正整数")
    scan_interval_seconds = raw.get("scan_interval_seconds", DEFAULT_SCAN_INTERVAL_SECONDS)
    if (
        isinstance(scan_interval_seconds, bool)
        or not isinstance(scan_interval_seconds, int)
        or scan_interval_seconds < 1
    ):
        raise ConfigError("scan_interval_seconds 必须是正整数")
    recording_config = raw.get("recording") or {}
    if not isinstance(recording_config, dict):
        raise ConfigError("recording 必须是映射")
    video_encoder = recording_config.get("video_encoder", DEFAULT_VIDEO_ENCODER)
    if video_encoder not in SUPPORTED_VIDEO_ENCODERS:
        supported = ", ".join(sorted(SUPPORTED_VIDEO_ENCODERS))
        raise ConfigError(f"recording.video_encoder 必须是以下值之一: {supported}")

    base_dir = config_path.parent
    return AppConfig(
        output_dir=_resolve_directory(
            base_dir,
            raw.get("output_dir"),
            DEFAULT_OUTPUT_DIRECTORY,
            "output_dir",
        ),
        target_groups=normalized_groups,
        log_dir=_resolve_directory(
            base_dir,
            log_config.get("directory"),
            DEFAULT_LOG_DIRECTORY,
            "log.directory",
        ),
        log_retention_days=retention_days,
        video_encoder=video_encoder,
        scan_interval_seconds=scan_interval_seconds,
        linux=_parse_linux_config(raw.get("linux"), normalized_groups),
    )
