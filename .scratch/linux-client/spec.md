# Spec：Linux 原生钉钉直播监控录制与回放补录

## 背景

仓库目前只支持 Windows：`dingtalk.py` 用 Win32 句柄与 MaaFramework `Win32Controller`，`recorder.py` 用 WASAPI 回环 + Python 逐帧推流。Linux 客户端（`com.alibabainc.dingtalk` 9.0.0，Qt + CEF/NW.js）跑在 XWayland 上，没有任何 Win32 入口，现有代码在 Linux 上连导入都会失败（`ctypes.windll`、`pyaudiowpatch`）。

2026-12-10 的现场探查（证据目录 `/mnt/data/workspace/dingtalk-live-recorder/linux-client-check/`）确认了以下事实，本 spec 的架构据此确定：

- 显示器 1920×1080，XWayland `DISPLAY=:0`、`XAUTHORITY=/run/user/1000/.mutter-Xwaylandauth.N0G0Z3`；钉钉在 X11 下有真实顶层窗口，主窗口标题 `钉钉`，`WM_CLASS = com.alibabainc.dingtalk`，`_NET_WM_PID` 可用；标题写在 `_NET_WM_NAME`，`WM_NAME` 为空。
- 回放/播放窗口是独立顶层窗口，标题就是文件名（现场 `2026-12-10直播答疑.mp4`，1360×960），播放器左下角显示 `MM:SS / MM:SS`。
- 群文件面板在同一主窗口右侧：`文件 / 图片及视频 / 链接` 三个页签，列表里是文件夹（如 `26年-小品种专属`）与 `.mp4` 回放，默认排序 `从近到远`。
- `ffmpeg -f x11grab -window_id 0x80001d -i :0.0` 能稳定截取窗口内容（1022×640，与窗口几何一致）。
- `ffmpeg -f pulse -i auto_null.monitor` 能采集系统混音（本机只有 PipeWire 的 `auto_null` 虚拟 sink，无物理声卡）。
- `maafw==5.12.3` 有 `manylinux2014_x86_64` 轮子；用 `CustomController` + 仓库自带 `assets/resource/model/ocr` 模型，在 Linux 上成功识别 `未读1`、`小品种`、`公司群` 等文字，以及 `归属` 之类正文。
- 同一次 OCR 没识别出页签 `消息 1`（只识别到 `未读 1`），所以锚点定位不能沿用 Windows「消息 + 未读必须成对」的假设。
- XTest 点击此前已由用户实测可用（本次未再点击，避免干扰正在使用的钉钉）。

不能证明的部分必须写明，不得当已通过：没有真实直播、没有「人数已满」现场、没有直播结束概览窗现场；回放批量补录没有整批跑过。

## 目标

1. Linux 原生复刻 Windows 的监控主流程：定位主窗口 → 定位会话列表 → 按 `target_groups` 顺序检查 → 打开直播 → 互斥录制 → 检测结束 → 关闭概览窗口 → 恢复定时扫描。
2. 修复「进入直播间人数已满」：点击「正在直播」后没有出现直播窗口且界面出现人数已满提示时，记录后跳过该群，本轮与后续循环继续，不抛异常、不退出。
3. 修复「直播结束概览弹框未关闭」：录制结束后关闭钉钉的直播结束/统计类窗口并复核，失败只记警告。
4. 新增历史回放批量补录：在指定群的文件面板里逐个打开 `.mp4` 回放并录制，按稳定键去重、记录状态、支持中断恢复，避免漏录与重复录。
5. Windows 侧行为、测试与启动脚本不变；Linux 代码不导入 Windows 专用依赖。

## 非目标

- 不合 `main`，不部署生产，不启动/重启用户正在使用的钉钉或既有 Windows 服务。
- 不实现后台无头录制（仅作可选探索，不进验收）。
- 不实现下载原始 `.mp4` 代替录制（播放端下载按钮存在，但属于另一条产品路径）。
- 不做 GUI/托盘，不做多账号，不改 Windows 录制参数。

## 架构

按 `sys.platform` 在入口分派，Linux 单独一个包，复用配置、日志与纯函数：

```
src/dingtalk_live_recorder/
  __main__.py        # 改为调用 platform_entry.main()
  platform_entry.py  # linux -> linux.app.main；其余 -> app.main（原逻辑）
  config.py          # 新增可选 linux 配置段（默认值不改变 Windows 行为）
  logging_setup.py   # 复用，不改
  encoding.py        # 从 recorder.py 抽出的纯函数：探测/选择视频编码器与参数
  app.py             # Windows 入口，仅补入口分派所需的最小改动
  dingtalk.py        # Windows 自动化，不改
  recorder.py        # Windows 录制，仅改为引用 encoding.py
  linux/
    __init__.py
    x11.py           # 窗口枚举、截图、点击、滚动、聚焦、关闭、几何查询
    ocr.py           # maafw Resource/Tasker + CustomController 封装，返回纯 Python 结果
    ui.py            # 纯函数：锚点、会话 ROI、群名定位、直播标记、结束标记、人数已满
    session.py       # LinuxDingTalkSession：scan()、进入直播、人数已满跳过
    recorder.py      # LinuxLiveRecorder：x11grab + pulse 录制、结束检测、校验
    state.py         # BackfillState：状态文件读写、去重、恢复
    backfill.py      # ReplayBackfill：文件面板导航、逐条补录
    app.py           # run_linux_monitor / run_linux_application
```

职责边界：

- `x11.py`、`ocr.py` 是唯一碰外部系统的层（进程、X 连接）；`ui.py` 只吃 `OcrItem` 列表，可在没有显示器的机器上测。
- `session.py` 与 `backfill.py` 通过构造注入 `x11`/`ocr`/`recorder` 的可替换对象；测试用假实现。
- OCR 仍由 MaaFramework 执行，模型沿用仓库内 `assets/resource/model/ocr`，不新增模型文件。

## 公开接口（Linux）

窗口（`x11.py`）

```python
@dataclass(frozen=True)
class WindowInfo:
    window_id: int
    title: str          # 来自 _NET_WM_NAME
    x: int; y: int; width: int; height: int
    mapped: bool

def list_dingtalk_windows() -> list[WindowInfo]      # WM_CLASS=com.alibabainc.dingtalk，_NET_WM_PID 可读
def find_main_window(title: str = "钉钉") -> WindowInfo   # 无则抛 WindowNotFound
def capture(window: WindowInfo) -> numpy.ndarray     # BGR，窗口内容，尺寸=窗口几何
def click(window: WindowInfo, x: int, y: int) -> None # 窗口内坐标 -> XTest 绝对坐标
def scroll(window: WindowInfo, dx: int, dy: int) -> None
def focus(window: WindowInfo) -> None                # raise + set_input_focus
def close_window(window: WindowInfo) -> bool         # WM_DELETE_WINDOW，无协议时返回 False
def window_exists(window_id: int) -> bool
def window_geometry(window_id: int) -> tuple[int, int] | None
```

OCR（`ocr.py`）

```python
@dataclass(frozen=True)
class OcrItem:
    text: str
    box: tuple[int, int, int, int]   # x, y, w, h

class LinuxOcr:
    def __init__(self, asset_root: Path | None = None) -> None
    def recognize(self, image: numpy.ndarray, roi: tuple[int,int,int,int], expected: list[str]) -> list[OcrItem]
    def close(self) -> None
```

识别阈值与 Windows 保持一致（0.3），返回全部结果（`expected` 只作加权，不丢弃未命中项），`text` 为原始文本；归一化由 `ui.py` 做。

界面判定（`ui.py`，纯函数）

```python
def normalize_text(text: str) -> str
def find_anchor_pair(items, image_width, image_height) -> tuple[OcrItem, OcrItem] | OcrItem
def build_conversation_roi(anchor, items, image_width, image_height) -> tuple[int,int,int,int]
def find_target(items, group_name: str) -> OcrItem | None
def find_live_banner(items) -> OcrItem | None            # 含「正在直播」
def find_live_marker(items) -> OcrItem | None            # 以「直播」开头且不含「正在直播」
def find_end_marker(items) -> OcrItem | None             # 含「直播已结束」
def find_room_full(items) -> OcrItem | None              # 含「人数已满」
```

锚点规则（Linux 适配）：先找 `(消息|未读)\d*` 的全部匹配；同时有「消息」「未读」且落在同一行时按 Windows 规则成对取；只有「未读」时，用该行作为顶边锚点，左边界取该行左侧最近的会话行起点（同一行 `MM:SS` 或日期文本的最小 x），拿不到就用锚点 x − 锚点宽；右边界取锚点右侧。找不到任何锚点抛 `ConversationListNotFoundError`（与 Windows 同名异常语义一致，循环内按轮重试）。

会话（`session.py`）

```python
@dataclass(frozen=True)
class LiveWindow:
    group_name: str
    window_id: int

class LinuxDingTalkSession:
    @classmethod
    def open(cls, config: LinuxConfig) -> "LinuxDingTalkSession"
    def scan(self, groups: tuple[str, ...]) -> LiveWindow | None   # 人数已满的群跳过
    def close(self) -> None
```

`scan()` 每轮：聚焦主窗口 → 定位会话 ROI → 依序检查 → 命中直播则点横幅、等直播窗口（超时 10s）→ 校验直播标记；超时期间在主窗口与弹出窗里识别「人数已满」，命中则记 INFO 并继续下一个群；始终不命中则记 WARNING 并返回 `None`（等价 Windows 的超时重试）。全部群无法识别仍抛 `AllGroupsUnrecognizedError`（退出码 4）。

录制（`linux/recorder.py`）

```python
class LinuxLiveRecorder:
    def __init__(self, output_dir: Path, video_encoder: str, audio_source: str) -> None
    def record(self, window: WindowInfo, group_name: str, *, stop: Callable[[], bool] | None = None) -> Path
```

- 录：`ffmpeg -f x11grab -window_id <id> -framerate 30 -i <display> -f pulse -i <audio_source>`，视频 `scale=1280:720:force_original_aspect_ratio=decrease,pad=...`，`libx264|h264_nvenc` 与封 Windows 一致的参数，音频 `loudnorm=I=-16:TP=-1.5:LRA=11,aresample=async=1:first_pts=0`，AAC 128k/48k，先写 `<name>.part.mkv`。
- 停：检测到「直播已结束」、窗口消失或收到 Ctrl+C 时给 ffmpeg 发 SIGINT，等 30s，必要时 terminate；结束后 `ffprobe` 校验 h264/aac/1280×720/30fps，通过才改名为最终文件；校验失败保留 `.part.mkv` 并抛错。
- 结束检测按 1s 轮询窗口存在与几何（窗口缩放即失败并保留证据），按 2s 间隔用 OCR 查「直播已结束」（与 Windows 节奏一致）。

状态（`state.py`）

状态文件 `<output_dir>/.linux-backfill-state.json`，原子写（临时文件 + `os.replace`）：

```json
{"version": 1, "entries": {"<group>|<file>": {"status": "pending|recording|done|failed", "output": "...", "attempts": 1, "updated_at": "ISO8601", "error": ""}}}
```

恢复规则：加载时 `recording` 视为 `pending`；`done` 且输出文件存在（ffprobe 可读）才跳过，否则回 `pending`；遗留 `*.part.mkv` 删除并重录。去重键是 `群名 + 文件名`（同一回放不同群视为不同条目）。

补录（`backfill.py`）

```python
@dataclass(frozen=True)
class ReplayItem:
    group: str
    file_name: str
    title: str

class ReplayBackfill:
    def __init__(self, session, recorder, state, config, output_dir) -> None
    def run(self) -> list[ReplayResult]
```

流程：进群 → 点 `文件` 页签 → 需要时点开配置的文件夹 → 从上到下收集当前可见 `.mp4`（按 `name_pattern` 过滤）→ 逐条：已 done 跳过；点击文件打开播放窗口 → 用录制管线录像 → 检测播放结束（OCR 底部 `当前 / 总时长`，当前 ≥ 总时长或连续 10s 无变化即结束；另设总时长 +2 分钟硬超时）→ 关闭播放窗口 → 滚回列表继续 → 每条提交状态。数量上限 `max_recordings_per_run`（0 不限）。中途异常：当前条记 `failed` 与原因，继续下一条；整批不可继续时保存状态后退出。

## 配置

`config.yaml` 新增可选段，缺省值与旧配置完全兼容：

```yaml
linux:
  display: ""                 # 空 = 继承 DISPLAY
  audio_source: auto          # auto: 依次尝试 auto_null.monitor、default sink monitor
  replay:
    enabled: false
    group: ""                 # 必填（enabled 时），且必须在 target_groups 里
    folder: ""                # 兼容旧配置：folders 为空时等价 folders=[folder]；两者都空 = 根列表
    folders: []               # 可多个，依次进入；非空时优先于 folder
    name_pattern: ""          # 对文件名做 re.search，空 = 全部 .mp4
    max_recordings_per_run: 0 # 0 = 不限
    end_idle_seconds: 10      # 播放进度无变化的判定秒数
```

校验：`linux.audio_source` 非空；`replay.folder` 必须是字符串、`replay.folders` 必须是非空字符串列表；`folders` 为空且 `folder` 非空时按 `folders=(folder,)` 处理，两者都空表示直接扫描根列表，两者同时非空时以 `folders` 为准；`replay.enabled` 为真时 `group` 必须在 `target_groups` 中、`max_recordings_per_run >= 0`、`end_idle_seconds >= 3`；`name_pattern` 必须能编译。配置错误仍退出 2。

## 录制文件

- 直播：沿用 `群名_YYYYMMDD_HHMMSS.mkv`。
- 补录：`群名_回放_<文件名去扩展名>_<YYYYMMDD_HHMMSS>.mkv`，文件名里的路径分隔符与 Windows 非法字符替换为 `_`。
- 全部经 `ffprobe` 校验；失败文件保留 `.part.mkv` 供排查。

## 错误与退出码

沿用 `0/1/2/3/4`。Linux 额外约定：

- 单个群「人数已满」「直播窗口超时」「未识别」只影响该轮该群，循环继续。
- 录制失败、概览窗口关闭失败：记 ERROR/WARNING，清理窗口后继续循环，不退出。
- 配置错误 2、钉钉窗口不可用 3、全部群不可识别 4、未预期异常 1。

## 测试与证据

- `ui.py`、`state.py`、配置校验、ffmpeg 参数构造走单元测试；OCR 用 PIL + 本机 Noto CJK 字体现场渲染文字生成图片，**不提交真实钉钉截图**（避免把用户群名、课程画面带进公开仓库）。
- `backfill.py` 的起始确认与结束判定走表驱动单元测试：起始进度读不出时最多重试 3 次，仍无法确认则当前条记 `failed`（不写 `done`、不进入 idle 兜底）；只有已观察到正常推进后，OCR 读不出进度时才按 idle 停止并记 WARNING；初始 `00:00 / 00:00` 或停在结尾不会立刻判结束。
- X11 层用假后端测坐标换算与错误分支；`ffmpeg` 录制用 `lavfi` 合成画面与 `anullsrc/sine` 音频做集成测试，验证 mux 与 `ffprobe` 校验，不需要图形会话。
- 需要真实 X 的测试用环境变量开关，缺 DISPLAY 时跳过。
- 能证明：窗口枚举、截图、录制、mux、校验、状态恢复、扫描决策。不能证明：真实直播、人数已满、结束概览窗、整批补录；这些只写证据边界与手工 smoke 步骤，不得写成通过。

## 交付

- 分支 `feat/linux-client`，每 issue 一次提交；不合 `main`，用户批准前保留分支与 worktree。
- README 增加 Linux 章节：依赖（ffmpeg、PipeWire/Pulse 服务、XWayland、Python 3.12–3.14）、安装（Linux 上 `pyaudiowpatch` 由平台标记跳过）、配置、运行、退出码、回放补录用法、已知限制与证据边界。
- `.scratch/linux-client/review/` 保存审查与集成验证记录，不提交仓库。

## 风险

- 「人数已满」文案与弹窗形态未现场取证，检测词按「人数已满」子串实现，可配置扩展；不得宣称已复现。
- 直播窗口与主窗口同为 `com.alibabainc.dingtalk`，靠标题/新窗口出现/内容标记区分；播放窗口标题是 `.mp4`，直播标题未知，可能需要按「点击后新出现且底部无播放控件」判定，实现需留记录。
- 回放播放时长与录制等长（34 分钟级），批量补录耗时线性增长；用状态文件与去重保证可分批续跑。
- XWayland 下窗口截图依赖窗口内容被合成；最小化或被遮挡时不保证正确，录制前需聚焦并校验几何。
