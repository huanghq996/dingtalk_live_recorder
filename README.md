# 钉钉群直播自动录制器

钉钉群直播监控与自动录制项目，支持 Windows 与 Linux（X11/XWayland）原生运行。程序启动后会自动连接或启动钉钉，按照配置的群聊优先级扫描直播状态，并在发现直播后开始录制。

- Windows：沿用原实现（Win32 + MaaFramework Win32Controller + WASAPI 回环），行为未改动。
- Linux：原生 X11/XWayland 窗口控制 + MaaFramework OCR + `ffmpeg` 的 `x11grab`/Pulse 混音录制，另支持群文件历史回放批量补录。

## 功能

- 自动查找并启动钉钉。
- 每轮扫描完成后按 `scan_interval_seconds` 等待；默认 15 秒。
- 支持配置多个目标群聊，列表顺序即直播选择优先级。
- 同一时间只录制一个直播。
- 录制期间暂停定时扫描，不会并发打开或录制其他直播。
- 直播结束后自动生成 MKV 文件，然后恢复定时扫描。
- 直播结束后自动关闭直播统计窗口，避免影响后续自动化。
- 自动创建录制结果目录和日志目录。
- 日志按天轮转，并根据配置清理过期日志。
- 使用 WASAPI 回环录制系统播放声音，不录制麦克风。

## Linux（X11/XWayland）

Linux 使用独立实现（`src/dingtalk_live_recorder/linux/`），不导入任何 Windows 专用依赖：窗口控制走 X11，OCR 沿用仓库内 `assets/resource/model/ocr` 模型，录制由 `ffmpeg` 直接抓取窗口画面与 Pulse monitor 音源。

### 环境要求

- Ubuntu（本机验证环境为 GNOME + XWayland，`DISPLAY=:0`），钉钉以 X11 窗口存在，`WM_CLASS=com.alibabainc.dingtalk`，主窗口标题 `钉钉`。
- 钉钉 Linux 客户端 `com.alibabainc.dingtalk` 9.0.0，已登录，主窗口未被最小化。
- `ffmpeg`、`ffprobe` 已加入 `PATH`。
- PipeWire 或 PulseAudio 正在运行，且存在可采集的 monitor 音源（本机只有 `auto_null.monitor`，没有物理声卡）。
- Python 3.12–3.14，[uv](https://docs.astral.sh/uv/)。

检查环境：

```bash
uv --version
ffmpeg -version | head -1
ffprobe -version | head -1
python3 --version
echo "$DISPLAY"
pactl get-default-sink || echo "无默认 sink（仅 PipeWire 虚拟输出时正常）"
```

### 安装

```bash
cd /path/to/dingtalk_live_recorder
uv sync
```

`pyaudiowpatch` 是 Windows 专用的 WASAPI 依赖，在 `pyproject.toml` 中以 `sys_platform == 'win32'` 标记，Linux 上不会安装，也不会被导入。其余依赖（`maafw`、`python-xlib`、`pyyaml`）在 Linux 上有可用轮子。

### 配置

Linux 使用 `config.yaml` 中可选的 `linux` 段；缺少该段时全部取默认值，旧配置无需改动。

<!-- linux-config:start -->
```yaml
linux:
  display: ""                 # 空 = 继承 DISPLAY 环境变量
  audio_source: auto          # auto: 依次尝试 auto_null.monitor、默认 sink 的 monitor
  replay:
    enabled: false            # 回放补录总开关；--backfill 要求为 true
    group: ""                 # 补录群名，enabled 时必须填写且必须在 target_groups 中
    folders: []               # 群文件抽屉里的文件夹名列表（依次进入）；空 = 根列表
    folder: ""                # 兼容旧配置：folders 为空时等价 folders=[folder]；两者都空 = 根列表
    days: 0                   # 只保留文件名日期在最近 N 天内的回放；0 = 不限制
    name_pattern: ""          # 对文件名做 re.search 过滤；空 = 全部 .mp4
    max_recordings_per_run: 0 # 单次补录条数上限；0 = 不限
    end_idle_seconds: 10      # 播放进度无变化的判定秒数；enabled 时不得小于 3
```
<!-- linux-config:end -->

| 键 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `linux.display` | 字符串 | `""` | X11 DISPLAY；留空继承环境变量。 |
| `linux.audio_source` | 非空字符串 | `auto` | `auto` 时依次探测 `auto_null.monitor` 与默认 sink 的 `.monitor`；也可写死音源名。 |
| `linux.replay.enabled` | 布尔 | `false` | 回放补录开关；`--backfill` 模式要求为 `true`。 |
| `linux.replay.group` | 字符串 | `""` | 补录目标群，必须出现在 `target_groups` 中。 |
| `linux.replay.folders` | 字符串列表 | `[]` | 群文件抽屉里依次进入的文件夹名；非空时优先于 `folder`。 |
| `linux.replay.folder` | 字符串 | `""` | 兼容旧配置的单个文件夹名：`folders` 为空且 `folder` 非空时等价 `folders: [folder]`；两者都空表示直接扫描根列表。 |
| `linux.replay.days` | 整数 | `0` | 只保留文件名日期（`YYYY-MM-DD` 或 `YYYYMMDD`）在最近 N 天内的回放；`0` 不限；解析不出日期的文件记 WARNING 并跳过。 |
| `linux.replay.name_pattern` | 字符串 | `""` | 正则，作用于文件名；必须能编译。 |
| `linux.replay.max_recordings_per_run` | 整数 | `0` | 单次补录处理上限，`0` 不限。 |
| `linux.replay.end_idle_seconds` | 整数 | `10` | 播放进度连续无变化多少秒判定回放结束，不得小于 `3`。 |

校验规则：`linux` 必须是映射；`audio_source` 不能为空；`replay.folder` 必须是字符串、`replay.folders` 必须是非空字符串列表、`days >= 0`；`replay.enabled` 为真时 `group` 必填且在 `target_groups` 中、`max_recordings_per_run >= 0`、`end_idle_seconds >= 3`、`name_pattern` 必须能编译；不满足时按配置错误退出码 `2` 退出。

### 运行

监控模式（默认，与 Windows 主流程等价）：

```bash
uv run python -m dingtalk_live_recorder
```

回放批量补录模式：

```bash
uv run python -m dingtalk_live_recorder --backfill
```

查看帮助（包含模式与退出口径）：

```bash
uv run python -m dingtalk_live_recorder --help
```

Linux 下 `uv run python -m dingtalk_live_recorder` 与 `uv run dingtalk-live-recorder` 等价，二者都经 `dingtalk_live_recorder.platform_entry` 按平台分派；`start-recorder.ps1` / `stop-recorder.ps1` 仅适用于 Windows。

Linux 监控流程：聚焦钉钉主窗口 → 在会话列表里按 `target_groups` 顺序找「正在直播」横幅 → 点击进入直播窗口（最多等 10 秒）→ 直播窗口消失或每 2 秒 OCR 命中「直播已结束」后停止 → 关闭直播统计/结束类窗口（失败只记警告）→ 恢复定时扫描。某群「人数已满」或本次进入超时只跳过该群，循环继续。

回放补录流程：进群 → 点聊天头部「文件夹」图标打开 480x594 群文件抽屉 → 打开 `文件` 页签 → 按 `replay.folders` 依次进入文件夹（为空时取 `replay.folder`，两者都空则直接扫根列表）→ 从上到下收集 `.mp4`（按 `days` 过滤）→ 逐条打开回放窗口录制 → 按下文「录制文件」命名并校验 → 滚动列表继续，直到没有新条目。已完成的条目不重复录制，中断后再次执行会跳过 `done` 条目。

### 日志

日志位置与 Windows 相同：默认 `logs/dingtalk-live-recorder.log`（相对 `config.yaml` 所在目录，可用 `log.directory` 覆盖），每天轮转并按 `log.retention_days` 清理过期文件。启动、扫描决策、人数已满跳过、补录每条结果与录制校验结论都写在日志里。

### 录制文件

- 直播：`<群名>_YYYYMMDD_HHMMSS.mkv`，例如 `小品种_20261210_133651.mkv`。
- 补录：`<群名>_回放_<文件名去扩展名>_YYYYMMDD_HHMMSS.mkv`。
- 文件名中的 `< > : " / \ | ? *` 与首尾空格、点会被替换或去除；空结果回退为「直播」。
- 启动时先写 `*.part.mkv`，`ffprobe` 校验通过后才去掉 `.part`；校验失败保留 `*.part.mkv` 与 `*.part.mkv.ffmpeg.log` 供排查。去掉 `.part` 后还会用 `ffmpeg -af volumedetect` 读音频平均音量，均值 ≤ -80 dB 判为「音频静音」并按录制失败处理（保留最终 `.mkv`，补录条目标 `failed`）；读不到音量统计只记 WARNING 放行。
- 补录状态文件：`<output_dir>/.linux-backfill-state.json`（去重键为 `群名|文件名`）；条目在录制前记录本次最终输出与 `.part` 路径，恢复时只清理该条目记录的确切 `.part` 文件及其 `.ffmpeg.log`，旧状态缺该字段时保留无法归属的残片并记 WARNING。
- 录制参数：H.264（`libx264`/`h264_nvenc`）、1280×720、30 FPS、AAC 128 kbps/48 kHz，音频经 `loudnorm`；配置含义与 Windows 一致。

### 退出码

与下文「退出码」表一致：`0` 正常停止/Ctrl+C，`1` 未预期运行错误，`2` 配置或目录错误，`3` 钉钉窗口/OCR 初始化失败，`4` 配置的群聊全部无法识别。Linux 额外约定：

- 单个群「人数已满」「直播窗口超时」「未识别」只影响该轮该群，不退出。
- 单条补录失败记为 `failed` 后继续下一条；文件面板不可用等整批不可继续的情况返回 `1`。
- 录制校验失败、概览窗口关闭失败只记 ERROR/WARNING，不改变退出码。
- 录制中收到 Ctrl+C 时先收尾 ffmpeg 并校验；即使校验失败也保留 `.part.mkv` 与 `.ffmpeg.log`，随后按中断退出 `0`。

### 常见问题

**找不到钉钉窗口（退出码 3）**：确认钉钉正在运行、主窗口标题是 `钉钉`、窗口未被最小化；`echo "$DISPLAY"` 与进程环境的 DISPLAY 一致，必要时在 `linux.display` 固定。

**OCR 识别不到群名/页签**：目标群必须出现在当前可见会话列表；钉钉界面缩放或主题变化、窗口被其他窗口遮挡都会影响识别。Linux 适配不要求「消息」与「未读」同时出现，只识别到 `未读N` 也能定位列表。

**录制没有声音**：确认 PipeWire/Pulse 有 monitor 源（`pactl list short sources` 里有 `.monitor`），钉钉应用音量不为 0。`audio_source: auto` 会依次探测 `auto_null.monitor` 与默认 sink 的 monitor，全部失败时报「没有可用的系统音频源」并保留 `.part.mkv`。

**进入直播间提示人数已满**：属于预期行为，日志记录 `人数已满` 后跳过该群，本轮与后续循环继续扫描其他群。该文案按「人数已满」子串匹配，未在现场环境复现（见下节）。

## 已知限制与证据边界（Linux）

以下限制直接影响可用性，均有明确证据或明确未验证，请按实际现象使用；不要把未复现场景当成已通过。

- **真实直播未在本机复现**：本仓库的自动化验证只覆盖窗口枚举、截图、mux、`ffprobe` 校验、状态恢复与扫描决策；真正接入一场直播的整链路需要用户在场，按 [docs/linux-smoke.md](docs/linux-smoke.md) 手工执行并记录结果。
- **「人数已满」未复现**：检测按「人数已满」子串实现，弹窗形态与文案未取证；命中后只跳过该群。若实际文案不同，需要在 `ui.py` 调整匹配词（当前未提供配置开关）。
- **直播结束概览窗未复现**：关闭逻辑按标题匹配 `统计|直播详情|直播结束`，真实窗口标题未知；失败只记警告，可能残留窗口影响后续扫描。
- **整批回放补录未跑通**：单条打开/录制/去重/断点恢复由测试覆盖，文件列表滚动与连续多条的实际耗时未验证。
- **XWayland 遮挡/最小化限制**：窗口截图依赖合成器提供窗口内容；窗口被完全遮挡或被最小化时不保证截到正确画面，录制前需要聚焦并保持窗口可见。录制过程中窗口尺寸变化会判为失败并保留 `.part.mkv`。
- **录制时长等于回放时长**：补录按实时播放录制，34 分钟回放就要跑 34 分钟，批量补录耗时随条数线性增长；用状态文件分批续跑，不要指望倍速。
- **Windows 行为未改动**：Linux 代码只新增 `linux/` 包与平台分派，`dingtalk.py`/`recorder.py` 的 Windows 路径和 PowerShell 脚本保持不变；Windows 上仍用 `uv run pytest` 验证回归（见「测试」），不要用 Linux 的验证结果代替 Windows 验证。

## 环境要求（Windows）

以下为 Windows 说明；Linux 见上一节。

- Windows 10 或 Windows 11。
- Python 3.12～3.14。
- [uv](https://docs.astral.sh/uv/)。
- 钉钉 Windows 桌面客户端，并已登录账号。
- FFmpeg 和 FFprobe，且二者均已加入 `PATH`。
- 至少一个可用的 Windows 音频播放端点，例如扬声器、耳机、HDMI 音频或虚拟声卡。

检查运行环境：

```powershell
uv --version
ffmpeg -version
ffprobe -version
```

## 安装依赖（Windows）

进入项目目录：

```powershell
cd D:\workspace\huanghq\dingtalk_live_recorder
uv sync
```

`uv` 会根据 `pyproject.toml` 和 `uv.lock` 创建 `.venv` 并安装锁定版本的依赖。

## 配置（Windows）

程序读取项目根目录下的 `config.yaml`：

```yaml
# 录制结果目录。相对路径以 config.yaml 所在目录为基准。
# 未配置或留空时使用 recordings。
output_dir: recordings

# 目标群聊。顺序即直播选择优先级。
target_groups:
  - 小品种
  - Lcai学员群14


# 每轮扫描完成后的等待时间，单位为秒；默认 15。
scan_interval_seconds: 15

# 视频编码器：auto 优先使用 NVIDIA GPU（NVENC），不可用时回退到 CPU。
# 也可设为 libx264 或 h264_nvenc。
recording:
  video_encoder: auto
log:
  # 日志目录。相对路径以 config.yaml 所在目录为基准。
  # 未配置或留空时使用 logs。
  directory: logs

  # 日志保存天数，必须是大于 0 的整数。
  retention_days: 30
```

### 录制目录

`output_dir` 支持相对路径和绝对路径。

未配置时默认为：

```text
项目目录\recordings
```

示例：

```yaml
output_dir: D:\recordings\dingtalk
```

目录不存在时会自动创建。目录创建失败时，程序异常退出。

### 扫描间隔

`scan_interval_seconds` 是每轮扫描**完成后**的等待秒数，必须是正整数，默认 `15`。例如设为 `30` 后，程序会在每轮扫描结束或录制结束后等待 30 秒再继续扫描。

### 视频编码器

`recording.video_encoder` 可取：

- `auto`（默认）：启动时以一帧实际编码测试 NVIDIA NVENC；成功则使用 GPU，失败时记录原因并回退到 CPU `libx264`。
- `libx264`：强制使用 CPU 软件编码。
- `h264_nvenc`：强制使用 NVIDIA NVENC；驱动、显卡或 FFmpeg 不可用时，启动失败而不会静默降级。

GPU 仅负责 H.264 编码。当前截图、Python 帧传输、OCR 前后处理和 WASAPI 音频采集仍在 CPU；详细录制路径请以日志中的 `H.264/h264_nvenc` 或 `H.264/libx264` 为准。

### 目标群聊和优先级

`target_groups` 必须是非空字符串列表：

```yaml
target_groups:
  - 第一优先级群聊
  - 第二优先级群聊
  - 第三优先级群聊
```

程序按照从上到下的顺序检查群聊。当多个群聊同时直播时，只打开并录制第一个检测到的直播。

如果本轮扫描能够识别至少一个目标群聊，但没有发现直播，程序会继续定时扫描。如果配置中的群聊全部无法识别，程序会记录错误并退出。

目标群聊需要出现在钉钉当前可见的会话列表区域内。群聊被折叠、隐藏或未显示在当前列表中时，OCR 可能无法识别。

### 日志

日志默认写入：

```text
项目目录\logs\dingtalk-live-recorder.log
```

日志每天轮转。程序启动时也会删除超过 `log.retention_days` 天的历史轮转日志。

## 运行（Windows）

```powershell
cd D:\workspace\huanghq\dingtalk_live_recorder
uv run dingtalk-live-recorder
```

也可以通过 Python 模块运行：

```powershell
uv run python -m dingtalk_live_recorder
```

按 `Ctrl+C` 停止程序。如果正在录制，程序会先停止音视频编码并尝试完成当前录制文件。

## 后台运行

后台启动：

```powershell
powershell -ExecutionPolicy Bypass -File .\start-recorder.ps1
```

停止后台进程：

```powershell
powershell -ExecutionPolicy Bypass -File .\stop-recorder.ps1
```

启动脚本将进程 ID 写入 `logs\dingtalk-live-recorder.pid.json`，并拒绝重复启动。停止脚本会终止该进程及其子进程；若正在录制，当前未完成的录制无法保证合并为最终 MKV 文件。

## 运行流程

1. 读取并校验 `config.yaml`。
2. 创建录制结果目录和日志目录。
3. 查找已经运行的钉钉主窗口；未找到时自动启动钉钉。
4. 初始化 MaaFramework OCR 和窗口控制器。
5. 按照 `target_groups` 顺序检查群聊。
6. 没有直播时按 `scan_interval_seconds` 等待，然后开始下一轮扫描。
7. 发现直播时打开直播窗口并暂停后续扫描。
8. 同步录制视频和系统播放音频。
9. 检测到“直播已结束”或直播窗口关闭后停止录制。
10. 合并音视频、校验录制文件，然后恢复定时扫描。

程序使用单线程扫描循环控制录制状态，因此不会同时录制两个直播，也不会在录制过程中积压定时扫描任务。

## 录制结果（Windows）

默认输出文件名：

```text
群聊名称_YYYYMMDD_HHMMSS.mkv
```

例如：

```text
小品种_20260824_133651.mkv
```

录制参数：

- 容器：Matroska（MKV）。
- 视频：H.264、1280×720、30 FPS。
- 音频：AAC、128 kbps、48 kHz。
- 音频来源：默认 Windows 播放设备的 WASAPI 回环端点。
- 音量处理：FFmpeg `loudnorm`，目标综合响度约为 -16 LUFS。

录制完成后会使用 FFprobe 校验视频编码、音频编码、分辨率和帧率。校验成功后才删除中间音视频文件。

## 音频注意事项（Windows）

程序不要求连接物理音箱，但 Windows 必须存在有效的播放端点，例如：

- 扬声器或耳机。
- HDMI/显示器音频。
- USB 或蓝牙音频设备。
- 虚拟声卡或虚拟音频线。

系统完全没有可用播放端点时，WASAPI 回环初始化会失败，无法录制声音。

不同声卡和驱动对系统主音量、静音与回环录音的处理可能不同。为避免录到静音：

- 不要将钉钉的应用音量设为 0。
- 录制期间保持默认播放设备启用。
- 不要在录制期间切换默认播放设备。
- 对目标电脑先进行一次短时直播录制验证。

## 退出码

| 退出码 | 含义 |
| ---: | --- |
| `0` | 正常停止，包括收到 `Ctrl+C` |
| `1` | FFmpeg、录音、OCR 或其他未预期运行错误 |
| `2` | 配置错误、录制目录创建失败或日志目录创建失败 |
| `3` | 找不到钉钉、钉钉启动失败或钉钉自动化初始化失败 |
| `4` | `target_groups` 中所有群聊均无法识别 |

## 常见问题（Windows）

### 程序提示未找到 FFmpeg

确认 `ffmpeg.exe` 和 `ffprobe.exe` 已加入当前终端的 `PATH`：

```powershell
ffmpeg -version
ffprobe -version
```

修改环境变量后需要重新打开终端。

### 程序找不到钉钉

程序会检查：

- 当前正在运行的钉钉进程。
- `PATH` 中的 `DingTalk.exe`。
- `%LOCALAPPDATA%`、`%ProgramFiles%` 和 `%ProgramFiles(x86)%` 下的常见安装目录。
- 当前项目运行电脑使用的 `D:\install\DingDing` 安装目录。

如果钉钉安装在其他自定义目录，可以把 `DingTalk.exe` 所在目录加入 `PATH`。

### 群聊全部无法识别

检查以下条件：

- `target_groups` 中的名称与钉钉显示名称一致。
- 目标群聊位于当前可见的会话列表中。
- 钉钉主窗口没有被其他窗口遮挡或缩放到异常尺寸。
- Windows 显示缩放和钉钉界面没有在运行期间发生变化。

### 录制文件没有声音

检查：

- Windows 是否存在已启用的默认播放设备。
- 钉钉和系统音量混合器是否静音。
- 录制过程中是否切换了默认播放设备。
- 声卡驱动是否允许在静音状态下进行 WASAPI 回环录音。

### 直播期间为什么不再扫描其他群聊

这是预期行为。当前录制调用会阻塞扫描循环，直到直播结束并完成音视频合并。这样可以保证任意时刻最多只有一个直播录制任务。

## 测试

全量测试（Windows 与 Linux 通用，Windows 上仍用同一条命令验证回归）：

```bash
uv run pytest
```

Linux 额外说明：

- `tests/test_linux_ocr_ui.py` 用 PIL + 本机 Noto CJK 字体现场渲染文字生成图片，不包含真实钉钉截图。
- `tests/test_linux_recorder.py::test_lavfi_recording_produces_verified_mkv` 用 `lavfi` 合成画面与音频走完整 mux + `ffprobe` 校验，不需要图形会话。
- `tests/test_linux_docs.py` 校验本文 Linux 配置键与 `config.py` 接受键一致、`.gitignore` 覆盖运行时产物、`--help` 含两种模式与退出口径。

测试覆盖配置默认值、群聊优先级、录制互斥、目录创建、日志清理以及主要异常退出路径；Linux 侧另覆盖窗口层换算、扫描决策、人数已满跳过、概览窗关闭、回放补录去重与断点恢复。真实直播、人数已满现场、结束概览窗与整批补录需要用户在场，按 [docs/linux-smoke.md](docs/linux-smoke.md) 手工验证。
