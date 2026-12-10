"""交付文档一致性测试：README 配置键、忽略规则与 --help 文本。

README 的 Linux 配置示例必须与 ``config.py`` 真正读取的键一一对应；缺一个或
多一个都会让照抄配置的用户踩到默认值之外的坑，因此这里用 AST 解析
``config.py`` 的 ``raw.get(...)`` 调用，而不是照着 dataclass 字段猜。
"""

from __future__ import annotations

import ast
import fnmatch
import re
from pathlib import Path

import pytest
import yaml

from dingtalk_live_recorder.linux import app as linux_app

PROJECT_ROOT = Path(__file__).resolve().parents[1]
README_PATH = PROJECT_ROOT / "README.md"
CONFIG_PATH = PROJECT_ROOT / "src" / "dingtalk_live_recorder" / "config.py"
GITIGNORE_PATH = PROJECT_ROOT / ".gitignore"
CONFIG_START_MARKER = "<!-- linux-config:start -->"
CONFIG_END_MARKER = "<!-- linux-config:end -->"


def _accepted_keys(function_name: str) -> set[str]:
    tree = ast.parse(CONFIG_PATH.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == function_name:
            keys: set[str] = set()
            for call in ast.walk(node):
                if (
                    isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Attribute)
                    and call.func.attr == "get"
                    and call.args
                    and isinstance(call.args[0], ast.Constant)
                    and isinstance(call.args[0].value, str)
                ):
                    keys.add(call.args[0].value)
            return keys
    raise AssertionError(f"config.py 中找不到函数 {function_name}")


def _readme_linux_config() -> dict:
    text = README_PATH.read_text(encoding="utf-8")
    assert CONFIG_START_MARKER in text and CONFIG_END_MARKER in text, (
        "README 缺少 Linux 配置标记"
    )
    body = text.split(CONFIG_START_MARKER, 1)[1].split(CONFIG_END_MARKER, 1)[0]
    match = re.search(r"```yaml\n(.*?)```", body, re.S)
    assert match is not None, "Linux 配置标记之间缺少 yaml 代码块"
    data = yaml.safe_load(match.group(1))
    assert isinstance(data, dict) and set(data) == {"linux"}, (
        f"配置示例顶层应为单独的 linux 段，实际为 {sorted(data or {})}"
    )
    assert isinstance(data["linux"], dict)
    return data["linux"]


def test_readme_linux_keys_match_config_parser() -> None:
    linux_section = _readme_linux_config()

    assert set(linux_section) == _accepted_keys("_parse_linux_config")
    replay = linux_section.get("replay")
    assert isinstance(replay, dict)
    assert set(replay) == _accepted_keys("_parse_replay_config")
    assert {"folder", "folders"} <= set(replay)


def _gitignore_patterns() -> list[str]:
    patterns: list[str] = []
    for line in GITIGNORE_PATH.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("!"):
            continue
        patterns.append(stripped)
    return patterns


def _ignored(relative_path: str) -> bool:
    path = Path(relative_path)
    for pattern in _gitignore_patterns():
        if pattern.endswith("/"):
            if relative_path == pattern[:-1] or relative_path.startswith(pattern):
                return True
            continue
        if fnmatch.fnmatch(relative_path, pattern):
            return True
        if "/" not in pattern and fnmatch.fnmatch(path.name, pattern):
            return True
    return False


@pytest.mark.parametrize(
    "relative_path",
    [
        "recordings/.linux-backfill-state.json",
        "recordings/.linux-backfill-state.json.k3j9.tmp",
        "recordings/小品种_回放_2026-12-10直播答疑_20261210_120000.part.mkv",
        "recordings/小品种_回放_2026-12-10直播答疑_20261210_120000.part.mkv.ffmpeg.log",
        "custom-out/nested/x.part.mkv",
    ],
)
def test_gitignore_covers_linux_runtime_artifacts(relative_path: str) -> None:
    assert _ignored(relative_path), f".gitignore 未覆盖 {relative_path}"


def test_help_lists_modes_and_exit_codes(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        linux_app.main(["--help"])

    assert excinfo.value.code == 0
    output = capsys.readouterr().out
    assert "monitor" in output
    assert "--backfill" in output
    assert "退出码" in output
    for code in ("0", "1", "2", "3", "4"):
        assert f"{code} " in output
