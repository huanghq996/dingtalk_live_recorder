"""命令入口测试：pyproject 注册的控制台脚本按平台分派，不启动真实会话。"""

from __future__ import annotations

import importlib
import sys
import tomllib
import types
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PYPROJECT_PATH = PROJECT_ROOT / "pyproject.toml"
SCRIPT_NAME = "dingtalk-live-recorder"
LINUX_MODULE = "dingtalk_live_recorder.linux.app"
WINDOWS_MODULE = "dingtalk_live_recorder.app"


def _console_script_callable():
    scripts = tomllib.loads(PYPROJECT_PATH.read_text(encoding="utf-8"))["project"][
        "scripts"
    ]
    module_name, _, attribute = scripts[SCRIPT_NAME].partition(":")
    return getattr(importlib.import_module(module_name), attribute)


@pytest.mark.parametrize(
    ("platform", "module_name"),
    [
        ("linux", LINUX_MODULE),
        ("win32", WINDOWS_MODULE),
    ],
)
def test_console_script_dispatches_entry_module_by_platform(
    monkeypatch: pytest.MonkeyPatch, platform: str, module_name: str
) -> None:
    calls: list[str] = []
    for candidate in (LINUX_MODULE, WINDOWS_MODULE):
        stub = types.ModuleType(candidate)
        stub.main = lambda name=candidate: calls.append(name)
        monkeypatch.setitem(sys.modules, candidate, stub)
    monkeypatch.setattr(sys, "platform", platform)

    _console_script_callable()()

    assert calls == [module_name]
