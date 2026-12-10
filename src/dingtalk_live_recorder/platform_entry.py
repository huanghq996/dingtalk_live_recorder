"""按平台分派入口：Linux 走原生实现，其余平台保持原 Windows 逻辑。"""

from __future__ import annotations

import importlib
import sys
from types import ModuleType

WINDOWS_ENTRY_MODULE = "dingtalk_live_recorder.app"
LINUX_ENTRY_MODULE = "dingtalk_live_recorder.linux.app"


def entry_module_name(platform: str | None = None) -> str:
    if (platform if platform is not None else sys.platform) == "linux":
        return LINUX_ENTRY_MODULE
    return WINDOWS_ENTRY_MODULE


def load_entry_module(platform: str | None = None) -> ModuleType:
    return importlib.import_module(entry_module_name(platform))


def main() -> None:
    load_entry_module().main()
