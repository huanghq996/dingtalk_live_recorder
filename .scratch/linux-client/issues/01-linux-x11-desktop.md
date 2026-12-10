# 01 Linux X11 桌面控制层（窗口/截图/点击/滚动/关闭）

Status: pending
Blocked by: 无

## What to build

新增 `src/dingtalk_live_recorder/linux/__init__.py` 与 `src/dingtalk_live_recorder/linux/x11.py`，按 spec「公开接口（Linux）」实现窗口层，并完成平台入口注册（`platform_entry.py` + `__main__.py` 分派；`app.py` 只做最小入口改动）。本 issue 只做窗口层与入口，不碰 OCR、录制与扫描业务。

- `WindowInfo` 与列窗口：只认 `WM_CLASS` 含 `com.alibabainc.dingtalk`、`_NET_WM_NAME` 非空、`mapped` 为真的顶层窗口；标题从 `_NET_WM_NAME` 读（`WM_NAME` 在 CEF/NW.js 上为空，现场已确认）。
- `find_main_window(title="钉钉")` 找不到时抛 `WindowNotFound`（自定义异常，`__str__` 带已发现窗口标题列表）。
- `capture()` 用 `ffmpeg -f x11grab -window_id 0x<id> -i <display> -frames:v 1` 取一帧，返回 BGR `numpy.ndarray`；失败抛 `WindowCaptureError`，包含 stderr 摘要。
- `click(window, x, y)` 把窗口内坐标换算成屏幕绝对坐标，用 XTest 发按下/抬起；`scroll()` 用按钮 4/5；`focus()` 先将窗口 raise 再 `set_input_focus`；`close_window()` 发 `WM_DELETE_WINDOW`，窗口不支持该协议时返回 `False`；`window_exists()`、`window_geometry()` 直接查 X。
- 连接参数：`display` 为空时继承 `DISPLAY`/`XAUTHORITY`；每次调用失败要重连一次再报错，避免 X 连接被服务器回收后整轮扫描永久失效。
- 依赖：`python-xlib` 加进 `pyproject.toml` 主依赖；`pyaudiowpatch` 加 `sys_platform == 'win32'` 标记，保证 Linux 上 `uv sync` 可完成、Windows 依赖版本不变。

## 验收项

- [ ] `list_dingtalk_windows()` 与 `find_main_window()` 在假 X 后端（注入的窗口列表）上按标题、WM_CLASS、mapped、空标题过滤，返回 `WindowInfo` 字段完整；找不到时抛 `WindowNotFound` 且异常文本包含候选标题。
- [ ] 假后端下 `click(window, x, y)` 换算的绝对坐标等于 `window.x + x, window.y + y`；传入窗口外坐标抛 `ValueError`。
- [ ] `close_window()` 对支持 `WM_PROTOCOLS/WM_DELETE_WINDOW` 的窗口发出一条 `ClientMessage`；不支持时返回 `False` 且不抛异常。
- [ ] `capture()` 生成的 ffmpeg 参数包含 `-f x11grab`、`-window_id 0x<窗口 id>` 与 `-frames:v 1`；ffmpeg 返回非 0 时抛 `WindowCaptureError` 并带上 stderr 摘要（用假进程测试）。
- [ ] `linux` 配置缺省时 `import dingtalk_live_recorder.linux.x11` 在无 DISPLAY 环境不报错（导入期不建立 X 连接）。
- [ ] `python -m dingtalk_live_recorder --help` 在 Linux 与 Windows 分派到对应入口（测试用 monkeypatch `sys.platform` 验证 `platform_entry.main()` 选择正确模块）；Windows 入口行为不变。
- [ ] 本 issue 新增测试全部通过，且现有 Windows 测试在 Linux 上被正确跳过（`sys.platform != win32`）而不是收集期报错。

## 不做

- 不做 OCR、会话 ROI、录制、补录；不改 `dingtalk.py`、`recorder.py` 的实现语义；不改 Windows 启动脚本。
