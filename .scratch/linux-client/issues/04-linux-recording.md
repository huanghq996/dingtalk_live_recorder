# 04 Linux 录制管线（x11grab + Pulse 混音 → MKV）

Status: pending
Blocked by: 02

## What to build

新增 `src/dingtalk_live_recorder/linux/recorder.py`，并把编码器选择逻辑抽成平台无关的 `src/dingtalk_live_recorder/encoding.py`，Windows `recorder.py` 改为引用它、行为不变。

- `encoding.py`：`SOFTWARE_VIDEO_CODEC/NVIDIA_VIDEO_CODEC/AUTO_VIDEO_ENCODER`、`probe_nvidia_video_encoder`、`select_video_codec`、`video_codec_args` 原样迁出，Windows 模块保留同名再导入（现有 Windows 测试不改断言仍通过）。
- `LinuxLiveRecorder.record(window, group_name, *, stop=None)`：
  - 参数：`ffmpeg -hide_banner -y -f x11grab -window_id 0x<id> -framerate 30 -i <display> -f pulse -i <audio>`；视频 `scale=1280:720:force_original_aspect_ratio=decrease,pad=1280:720:(ow-iw)/2:(oh-ih)/2`；编码参数与 Windows 一致（h264, high, yuv420p, g=60, crf/cq 同值）；音频 `loudnorm=I=-16:TP=-1.5:LRA=11,aresample=async=1:first_pts=0`，AAC 128k、48kHz；输出 `<output_dir>/<安全群名>_<YYYYMMDD_HHMMSS>.part.mkv`。
  - 停止条件：`stop()` 返回真（由会话层注入）、窗口消失、OCR 每 2s 识别到「直播已结束」（复用 `ui.find_end_marker`）、收到 Ctrl+C。停止时给 ffmpeg 发 SIGINT，最多等 30s，再 terminate/kill。
  - 全程每秒检查窗口几何；尺寸变化视为失败（结束录制、保留文件、抛 `WindowResizedError`）。
  - 收尾：`ffprobe` 校验 h264/aac/1280×720/30fps，通过后 `.part.mkv` 改名为最终名；失败保留 `.part.mkv` 并抛 `RecordingVerificationError`。
  - 音频源 `auto`：依次探测 `auto_null.monitor` 与默认 sink 的 monitor（`pw-dump`/`pactl` 可用就用，都没有则只用配置值），失败抛 `AudioSourceError` 并在日志列出尝试过的名字。
- 资源占用：录制期间不在 Python 循环里逐帧，视频完全由 ffmpeg 抓取；OCR 结束检测复用会话层已有 tasker，复用失败时降级为仅窗口检测并记 WARNING。

## 验收项

- [ ] `encoding.py` 的 4 个函数在 Linux 测试里通过（NVENC 探测成功/失败/显式失败三态、codec 参数）；Windows 现有 `tests/test_recorder.py` 断言不变仍通过（Windows 环境执行）。
- [ ] 用 `lavfi` 合成输入（`testsrc` + `sine`）注入假 ffmpeg 命令的集成测试能产出 MKV，`ffprobe` 读到 h264/aac/1280×720/30fps（不依赖图形会话与声卡，测试通过参数替换把 `x11grab`/`pulse` 换成 `lavfi`）。
- [ ] 录制命令包含 `-f x11grab`、`-window_id 0x<id>`、`-f pulse -i <音源>`、`loudnorm`、`scale=1280:720`，且输出以 `.part.mkv` 结尾（参数级单测）。
- [ ] 停止路径：SIGINT 后 ffmpeg 正常退出 → 校验通过 → 文件名去掉 `.part`；校验失败保留 `.part.mkv` 并抛 `RecordingVerificationError`。
- [ ] 窗口在录制中消失 → 停止并完成收尾；几何变化 → 停止、保留文件、抛 `WindowResizedError`。
- [ ] 音频源 `auto` 在两个候选都不可用时抛 `AudioSourceError`，异常文本列出尝试过的音源名；配置显式音源时不探测其他名字。
- [ ] `close()`/异常路径不残留 ffmpeg 进程（假进程断言被 terminate/kill 且 wait 过）。

## 不做

- 不做回放补录业务与界面导航；不改 Windows 录制参数与 WASAPI 实现；不做后台无头录制。
