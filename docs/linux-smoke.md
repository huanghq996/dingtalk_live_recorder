# Linux 手工 smoke 清单

本清单用于在真实 Linux 桌面上验证 Linux 实现。仓库内的自动化测试只能证明窗口枚举、截图、mux、`ffprobe` 校验、状态恢复与扫描决策；下面标「需用户在场」的步骤**未在本机复现**，执行前不要预设结果，按实际现象记录。

约定：

- 所有命令在仓库根目录执行（`cd /path/to/dingtalk_live_recorder`）。
- 只读步骤（1–6）不会点击、移动或关闭钉钉窗口，可直接执行。
- 「需用户在场」步骤会点击用户正在使用的钉钉窗口，由用户确认后再做。
- 每条命令后写预期现象；与预期不符就是失败证据，不要改写成通过。
- 若终端里 `echo $DISPLAY` 为空（后台终端、ssh、服务会话），先进入图形会话环境，否则连接 X 会失败：

```bash
export DISPLAY=:0
export XAUTHORITY="$(ls /run/user/$UID/.mutter-Xwaylandauth.* 2>/dev/null | head -1)"
```

## 1. 环境自检（只读）

```bash
uv --version
ffmpeg -version | head -1
ffprobe -version | head -1
python3 --version
echo "$DISPLAY"
pactl list short sources | grep -F '.monitor' || echo '没有 .monitor 音源'
```

预期成功：`uv` 有版本号；`ffmpeg`/`ffprobe` 第一行是版本信息；Python 为 3.12–3.14；`$DISPLAY` 非空（如 `:0`）；至少列出一个 `.monitor` 音源（仅 PipeWire 虚拟输出时可能只有 `auto_null.monitor`）。

预期失败：`command not found` 或 `$DISPLAY` 为空——先在当前图形会话的终端里执行，或安装缺失组件，不要继续后续步骤。

## 2. 安装与帮助（只读）

```bash
uv sync
uv run python -m dingtalk_live_recorder --help
```

预期成功：`uv sync` 结束无错误（Linux 上不会安装 `pyaudiowpatch`）；`--help` 打印用法，包含默认 `monitor` 模式、`--backfill` 选项，以及 `0/1/2/3/4` 的退出口径，进程退出码为 `0`：

```bash
uv run python -m dingtalk_live_recorder --help >/dev/null; echo "exit=$?"
```

预期输出 `exit=0`。

预期失败：`--help` 报 `ModuleNotFoundError`——回到第 1 步确认 `uv sync` 成功。

## 3. 配置解析（只读）

```bash
uv run python -c "from pathlib import Path; from dingtalk_live_recorder.config import load_config; print(load_config(Path('config.yaml')).linux)"
```

预期成功：打印 `LinuxConfig(display='', audio_source='auto', replay=ReplayConfig(enabled=False, ...))` 形式的对象；说明 `config.yaml` 没有 `linux` 段时也使用默认值。

`--backfill` 在未启用补录时必须拒绝启动且不碰窗口：

```bash
uv run python -m dingtalk_live_recorder --backfill; echo "exit=$?"
```

预期成功：stderr 输出 `启动失败: --backfill 需要启用 linux.replay 并配置 replay.group`，`exit=2`。

预期失败：进程继续运行（说明校验缺失）或退出码不是 `2`。

## 4. 钉钉窗口发现（只读）

```bash
uv run python -c "from dingtalk_live_recorder.linux import x11; [print(hex(w.window_id), repr(w.title), f'{w.width}x{w.height}') for w in x11.list_dingtalk_windows()]"
```

预期成功：列出钉钉顶层窗口，至少包含 `title='钉钉'` 的主窗口。若窗口被最小化或不在当前虚拟桌面，可能为空。

```bash
uv run python -c "from dingtalk_live_recorder.linux import x11; w=x11.find_main_window(); print(hex(w.window_id), w.title, x11.window_exists(w.window_id))"
```

预期成功：打印主窗口 id、`钉钉`、`True`。

预期失败：`WindowNotFound`——钉钉未运行、主窗口标题被改或不在 XWayland 上，按 README「找不到钉钉窗口」排查；此处为只读操作，不会启动或点击钉钉。

## 5. 窗口截图（只读）

```bash
uv run python -c "from dingtalk_live_recorder.linux import x11; w=x11.find_main_window(); img=x11.capture(w); print(img.shape, img.dtype)"
```

预期成功：打印 `(高, 宽, 3)` 与 `uint8`，尺寸与窗口几何一致。

预期失败：全黑画面或尺寸为 0——钉钉可能被关到托盘（X 顶层仍 mapped 但 pixmap 全黑）；程序启动时会通过 SNI DBusMenu「打开钉钉」自动重试最多 5 秒。手工验证恢复路径（会请求显示主窗口，不重启钉钉）：

```bash
uv run python -c "from dingtalk_live_recorder.linux import x11, desktop; w=x11.find_main_window(); img=x11.capture(w); print('mean', float(img.mean())); desktop.ensure_main_window_visible(w, activator=desktop.SniMenuActivator()); print('recovered')"
```

预期成功：若原本全黑，命令会调用 SNI 菜单后打印 `recovered`；仍全黑时抛 `主窗口截图持续全黑`，按实际记录钉钉是否在托盘、SNI 菜单里是否有「打开钉钉」。

## 6. 离线录制管线（不需要图形会话，只读）

```bash
uv run pytest tests/test_linux_recorder.py::test_lavfi_recording_produces_verified_mkv -q
uv run pytest tests/test_linux_docs.py -q
```

预期成功：全部通过。第一条用 `lavfi` 合成画面/音频走 ffmpeg mux 与 `ffprobe` 校验；第二条校验 README 配置键、`.gitignore` 覆盖与 `--help` 文本。

预期失败：`ffmpeg`/`ffprobe` 不在 `PATH` 或编解码器缺失；先修复第 1 步。

## 7. 监控模式实机（需用户在场，未复现）

前提：用户已登录钉钉，`target_groups` 中至少一个群当前可见，且用户同意程序接管窗口点击。

```bash
uv run python -m dingtalk_live_recorder
```

预期现象（未复现，按实际记录）：

- 日志出现 `服务启动: mode=monitor` 与 `使用钉钉窗口: window_id=...`。
- 有直播时：日志 `暂停定时扫描并开始录制`，`output_dir` 出现 `*.part.mkv`，直播结束后变成 `<群名>_<时间戳>.mkv`；日志有 `录制文件完成` 与 `ffprobe` 校验结果。
- 无直播时：每 `scan_interval_seconds` 秒一轮，日志反复出现 `开始扫描群聊直播`。
- 按 `Ctrl+C`：日志 `收到 Ctrl+C，服务停止`，退出码 `0`。

失败现象：退出码 `3`（找不到窗口/OCR 初始化失败）、`4`（所有群不可识别）或录制文件停留在 `.part.mkv`（校验失败，日志带 ffmpeg 输出尾部）。

## 8. 人数已满跳过（需用户在场，未复现）

前提：存在一个已满员的直播群，且该群在 `target_groups` 里优先于其他群。

```bash
uv run python -m dingtalk_live_recorder
```

预期现象（未复现，按实际记录）：日志记录该群「人数已满」后继续检查下一个群，进程不退出、不抛异常；本轮结束后按间隔继续下一轮。

失败现象：进程异常退出，或卡在等待直播窗口。若实际提示文案不是「人数已满」，记录窗口截图中的真实文案（不要提交到仓库）。

## 9. 直播结束概览窗关闭（需用户在场，未复现）

前提：一场直播自然结束后，钉钉会弹出结束/统计窗口。

记录结束前后的钉钉顶层窗口：

```bash
uv run python -c "from dingtalk_live_recorder.linux import x11; [print(hex(w.window_id), repr(w.title)) for w in x11.list_dingtalk_windows()]"
```

预期现象（未复现）：录制结束后日志出现概览窗关闭记录；上一条命令的结果里不再有标题含 `统计`/`直播详情`/`直播结束` 的窗口。

失败现象：日志警告关闭失败且窗口残留；记录残留窗口标题，说明需要扩充匹配规则。

## 10. 回放补录（需用户在场）

先把 `config.yaml` 的 `linux.replay` 改为：

```yaml
linux:
  replay:
    enabled: true
    group: 小品种                  # 必须是 target_groups 里的群名
    folders: [26年-小品种专属]     # 留空 [] 表示直接扫描根列表
    days: 7                       # 只录最近 7 天；0 不限
    name_pattern: ""
    max_recordings_per_run: 1
    end_idle_seconds: 10
```

先确认群文件抽屉的基本事实（只读以外的点击由第 10 步整批覆盖）：

1. 群里点聊天头部「文件夹」图标（无文字，5 图标布局约 `(899, 66)`、6 图标布局约 `(859, 66)`），应弹出独立 `480x594` 抽屉；标题为空，内容在 CEF 子窗口里。
2. 抽屉顶部有「文件 / 图片及视频 / 链接」三个页签；列表默认 `从近到远`。
3. 进入文件夹后顶部出现 `< 群名 /文件夹名` 面包屑，点左侧箭头可返回。

然后用一条只读命令确认抽屉窗口能被枚举（抽屉已打开时执行）：

```bash
uv run python -c "from dingtalk_live_recorder.linux import x11; [print(hex(w.window_id), repr(w.title), f'{w.width}x{w.height}') for w in x11.list_dingtalk_windows(include_untitled=True) if (w.width, w.height) == (480, 594)]"
```

预期现象：恰好一行 `480x594` 的抽屉窗口；没有则说明抽屉未打开或尺寸变化，先按实际记录，不要改代码去猜。

然后执行：

```bash
uv run python -m dingtalk_live_recorder --backfill; echo "exit=$?"
```

预期现象：日志 `已进入回放目标群`、`已打开群文件抽屉`（或 `复用已打开的群文件抽屉`）、`已打开回放文件夹`、`已打开回放播放窗口`、`回放补录完成`；`output_dir` 出现 `<群名>_回放_<文件名>_<时间戳>.mkv` 与 `.linux-backfill-state.json`；退出码 `0`。

验收点击是否真实生效（XWayland 下 XTest 的 MotionNotify 到不了应用）：

- 点击后抽屉真的出现，而不是「日志说点了但窗口没动」；若只出现日志不出现抽屉，检查 `x11.click` 是否走了 `send_event` 到最深子窗口。
- 文件行点击后出现标题为文件名的播放窗口；滚动列表时列表确实移动。
- `days` 生效：列表里早于最近 N 天的文件不会进入录制，日志可看到跳过记录；文件名解析不出日期时出现 `无法从文件名解析日期，跳过` WARNING。

再次执行同一条命令：已 `done` 的条目日志为 `回放已录制，跳过`，不会重复录制。

失败现象：`回放补录页面错误`（找不到群/抽屉/页签/文件夹/播放窗口）时退出码 `1`；单条失败会记 `failed` 并在状态文件中保留 `error`。

## 11. 假补录后工作区仍然干净

不需要钉钉，只验证忽略规则：

```bash
mkdir -p smoke-out
uv run python -c "from pathlib import Path; from dingtalk_live_recorder.linux.state import BackfillState; s=BackfillState(Path('smoke-out')); s.mark('小品种|2026-12-10直播答疑.mp4','recording'); s.save()"
touch smoke-out/小品种_回放_2026-12-10直播答疑_20261210_120000.part.mkv
touch smoke-out/小品种_回放_2026-12-10直播答疑_20261210_120000.part.mkv.ffmpeg.log
git status --short
rm -rf smoke-out
```

预期成功：`git status --short` 无输出（状态文件、`.part.mkv` 与其 ffmpeg 日志均被忽略）。

预期失败：`git status` 列出上述文件——`.gitignore` 规则失效，补回 `.linux-backfill-state.json`、`*.part.mkv`、`*.part.mkv.ffmpeg.log`。
