# 06 Linux 文档、依赖说明与交付证据

Status: done
Blocked by: 05

## What to build

补齐可交付文档与运行入口说明，保证别人照 README 能在 Linux 上装好、跑起来、看懂限制。只改文档、注释与必要的入口帮助文本，不改业务行为。

- README 增加 Linux 章节：环境要求（Ubuntu/XWayland、ffmpeg/ffprobe、PipeWire 或 PulseAudio、Python 3.12–3.14、uv）、安装（Linux 上 `pyaudiowpatch` 由 `sys_platform` 标记跳过）、`config.yaml` 的 `linux` 段全部字段与示例、运行（监控 / 补录两种模式）、录制文件命名、退出码、日志位置、常见问题（找不到钉钉窗口、OCR 识别不到、没有声音、人数已满被跳过）。
- 已知限制与证据边界单独一节：真实直播、人数已满、结束概览窗、整批补录未在本机复现；XWayland 下窗口被遮挡/最小化的限制；录制与原回放等时长；Windows 行为未改动及如何验证。
- 增加手工 smoke 步骤（`docs/linux-smoke.md` 或 README 内）：逐个列出可复制的命令、预期现象与需要用户在场的步骤，禁止写成「已通过」。
- `pyproject.toml` 描述与 `--help` 文本更新为跨平台；`.gitignore` 补 Linux 运行时产物（`.linux-backfill-state.json`、`*.part.mkv`）。

## 验收项

- [x] README 的 Linux 章节字段与 `config.py` 实际接受的键一一对应（测试或脚本比对配置键集合，缺一或多一都失败）。
- [x] README 明确写出 Windows 不受影响，并给出 Windows 侧仍可用 `uv run pytest` 的说明。
- [x] 已知限制一节逐条覆盖 spec「测试与证据」里的不可证明项，且没有把任何未复现场景写成通过。
- [x] `docs/linux-smoke.md` 的每条命令可直接复制执行，包含预期的成功/失败现象。
- [x] `.gitignore` 新增项覆盖状态文件与 `.part.mkv`，`git status` 在跑过一次假补录后仍干净。
- [x] `python -m dingtalk_live_recorder --help`（Linux）列出监控与补录两种模式及退出口径。

## 不做

- 不改业务代码逻辑（只允许为了帮助文本/注释的最小改动）；不新增功能开关；不写不存在的验证结论。

## 验证记录

- `uv run pytest tests/test_linux_docs.py -q` → 7 passed（README 配置键与 `config.py` 的 `raw.get` 键集合逐层相等；`.gitignore` 覆盖状态文件、`.part.mkv` 及其 ffmpeg 日志；`--help` 含 monitor/backfill 与 0–4 退出码）。
- `uv run pytest -q` → 118 passed, 2 skipped（skip 为 Windows 专用用例）。
- `uv run python -m dingtalk_live_recorder --help` → 退出码 0，列出 monitor、`--backfill` 与退出口径。
- `uv run python -m dingtalk_live_recorder --backfill`（replay 未启用）→ `启动失败: --backfill 需要启用 linux.replay 并配置 replay.group`，exit=2，未触碰窗口。
- 假补录取证：在 `smoke-out/` 写 `.linux-backfill-state.json` 与两条 `.part.mkv*` 文件后 `git status --short` 未列出这些产物（仅列出本次改动文件）；目录已删除。
- 只读 smoke 步骤 4/5 在本机执行：`list_dingtalk_windows()` 返回 `钉钉`(1022x640) 等窗口，`capture()` 返回 `(640, 1022, 3) uint8`。
- 真实直播、人数已满、结束概览窗、整批补录未执行，只写入 `docs/linux-smoke.md` 的「需用户在场，未复现」步骤。
