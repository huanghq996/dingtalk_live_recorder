"""Linux 配置段解析与校验测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from dingtalk_live_recorder.config import (
    ConfigError,
    LinuxConfig,
    ReplayConfig,
    load_config,
)

BASE = """
output_dir: recordings
target_groups:
  - 小品种
  - 公司群
scan_interval_seconds: 20
"""


def _write_config(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_missing_linux_section_uses_defaults_and_keeps_windows_fields(tmp_path: Path) -> None:
    config = load_config(_write_config(tmp_path, BASE))

    assert config.linux == LinuxConfig()
    assert config.linux.replay == ReplayConfig()
    assert config.linux.display == ""
    assert config.linux.audio_source == "auto"
    assert config.linux.replay.max_recordings_per_run == 0
    assert config.linux.replay.end_idle_seconds == 10
    assert config.target_groups == ("小品种", "公司群")
    assert config.scan_interval_seconds == 20
    assert config.video_encoder == "auto"


def test_full_linux_section_is_parsed(tmp_path: Path) -> None:
    config = load_config(
        _write_config(
            tmp_path,
            BASE
            + """
linux:
  display: ":1"
  audio_source: auto_null.monitor
  replay:
    enabled: true
    group: " 小品种 "
    folders: [26年-小品种专属, 2025年回放]
    days: 7
    name_pattern: "直播"
    max_recordings_per_run: 3
    end_idle_seconds: 5
""",
        )
    )

    assert config.linux.display == ":1"
    assert config.linux.audio_source == "auto_null.monitor"
    assert config.linux.replay == ReplayConfig(
        enabled=True,
        group="小品种",
        folders=("26年-小品种专属", "2025年回放"),
        name_pattern="直播",
        max_recordings_per_run=3,
        end_idle_seconds=5,
        days=7,
    )


def test_replay_folder_is_alias_for_single_folder(tmp_path: Path) -> None:
    config = load_config(
        _write_config(
            tmp_path,
            BASE
            + """
linux:
  replay:
    enabled: true
    group: 小品种
    folder: " 26年-小品种专属 "
""",
        )
    )

    assert config.linux.replay.folders == ("26年-小品种专属",)


def test_empty_folder_and_folders_scan_root_list(tmp_path: Path) -> None:
    config = load_config(
        _write_config(
            tmp_path,
            BASE
            + """
linux:
  replay:
    enabled: true
    group: 小品种
    folder: ""
    folders: []
""",
        )
    )

    assert config.linux.replay.folders == ()


def test_replay_folders_take_precedence_over_folder(tmp_path: Path) -> None:
    config = load_config(
        _write_config(
            tmp_path,
            BASE
            + """
linux:
  replay:
    enabled: true
    group: 小品种
    folder: 旧目录
    folders: [A相册, B相册]
""",
        )
    )

    assert config.linux.replay.folders == ("A相册", "B相册")


INVALID_REPLAY_CASES = [
    (
        'linux:\n  replay:\n    enabled: true\n    group: ""\n',
        "linux.replay.group",
    ),
    (
        'linux:\n  replay:\n    enabled: true\n    group: 不存在的群\n',
        "linux.replay.group",
    ),
    (
        "linux:\n  replay:\n    enabled: true\n    group: 小品种\n"
        "    max_recordings_per_run: -1\n",
        "linux.replay.max_recordings_per_run",
    ),
    (
        "linux:\n  replay:\n    enabled: true\n    group: 小品种\n"
        "    end_idle_seconds: 2\n",
        "linux.replay.end_idle_seconds",
    ),
    (
        "linux:\n  replay:\n    enabled: true\n    group: 小品种\n"
        '    name_pattern: "("\n',
        "linux.replay.name_pattern",
    ),
    (
        'linux:\n  replay:\n    name_pattern: "["\n',
        "linux.replay.name_pattern",
    ),
    (
        'linux:\n  replay:\n    folder: ["26年-小品种专属"]\n',
        "linux.replay.folder",
    ),
    (
        'linux:\n  replay:\n    folders: 26年-小品种专属\n',
        "linux.replay.folders",
    ),
    (
        'linux:\n  replay:\n    folders: ["26年-小品种专属", ""]\n',
        "linux.replay.folders",
    ),
    (
        "linux:\n  replay:\n    days: -1\n",
        "linux.replay.days",
    ),
    (
        "linux:\n  replay:\n    days: 1.5\n",
        "linux.replay.days",
    ),
    (
        'linux:\n  audio_source: ""\n',
        "linux.audio_source",
    ),
]


@pytest.mark.parametrize(("section", "field"), INVALID_REPLAY_CASES)
def test_invalid_linux_config_names_the_field(
    tmp_path: Path,
    section: str,
    field: str,
) -> None:
    with pytest.raises(ConfigError) as excinfo:
        load_config(_write_config(tmp_path, BASE + section))

    assert field in str(excinfo.value)


def test_linux_section_must_be_mapping(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="linux 必须是映射"):
        load_config(_write_config(tmp_path, BASE + "linux: 1\n"))
