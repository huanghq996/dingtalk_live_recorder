# 03 Linux 监控扫描循环、人数已满处理与概览窗关闭

Status: pending
Blocked by: 02

## What to build

新增 `src/dingtalk_live_recorder/linux/session.py`、`src/dingtalk_live_recorder/linux/app.py`，并给 `config.py` 增加 `linux` 配置段（解析、校验、默认值），实现 Linux 的扫描主循环。

- `LinuxConfig`：`display`、`audio_source`、`replay`（`enabled/group/folder/name_pattern/max_recordings_per_run/end_idle_seconds`）。缺省值与旧配置完全兼容；校验规则按 spec「配置」节，错误抛 `ConfigError`（退出码 2）。
- `LinuxDingTalkSession.open()`：定位主窗口、聚焦、初始化 `LinuxOcr`；`close()` 幂等。
- `scan(groups)`：按 spec 流程执行——定位会话 ROI（失败抛 `ConversationListNotFoundError`）、依序检查群（识别不到记 WARNING 并视为未识别）、点击群聊、0.8s 后识别「正在直播」横幅、点横幅、等待新顶层窗口并校验直播标记（10s 超时）。等待期间同时检查「人数已满」提示：命中则关掉残留弹出窗，记 INFO 跳过该群继续下一个；既无窗口也无提示则记 WARNING，返回 `None`（不抛异常）。全部群未识别抛 `AllGroupsUnrecognizedError`。
- `run_linux_monitor(config, session, recorder, ...)`：与 Windows `run_monitor` 同构的单线程循环——扫描 → 有直播则 `recorder.record()`（互斥）→ 结束后关闭概览窗 → 等待 `scan_interval_seconds`；`max_scans` 与 `sleep` 注入保留。
- 概览窗关闭：`close_summary_windows(timeout=5s)` 关闭标题匹配 `统计|直播详情|直播结束` 的钉钉窗口（`x11.close_window`），返回关闭数量；协议不支持或超时记 WARNING，不抛错、不误关主窗口与正在播放的回放窗。
- `run_linux_application(config_path)`：加载配置、建目录、配日志、开 session/recorder、跑循环、按 spec 退出码返回；Ctrl+C 走收尾（停止录制、关 session）后退出 0。
- `platform_entry` 的 linux 分支接到 `linux.app.main`。

## 验收项

- [ ] 配置解析：缺 `linux` 段时得到全默认值且 Windows 行为不变；`replay.enabled: true` 但 `group` 为空、`group` 不在 `target_groups`、`max_recordings_per_run: -1`、`end_idle_seconds: 2`、非法 `name_pattern` 各自抛 `ConfigError` 且信息指出字段。
- [ ] 用假 session/recorder 跑 `run_linux_monitor`：按 `target_groups` 顺序扫描；有直播时只调用一次 `record`；`record` 后调用一次概览窗关闭；`record` 抛异常时循环不退出、关闭仍发生；`max_scans` 生效且间隔用注入的 sleep 计数。
- [ ] 假 session 模拟「第一个群人数已满、第二个群在直播」：`scan` 返回第二个群，第一个群不抛异常，日志出现跳过原因。
- [ ] 假 X11/OCR 下，点击横幅后 3 秒内出现带「直播」标记的新窗口 → 返回 `LiveWindow`；10 秒内无新窗口也无「人数已满」→ 返回 `None` 并产生 WARNING。
- [ ] 假 X11 下 `close_summary_windows` 只对标题匹配的窗口发关闭请求，主窗口和 `xxx.mp4` 播放窗不受影响；关闭失败（`close_window` 返回 False）时返回 0 并 WARNING。
- [ ] 全部群都识别不到时抛 `AllGroupsUnrecognizedError`；`run_linux_application` 映射为退出码 4，配置错误映射为 2，钉钉窗口不可用映射为 3。
- [ ] 概览窗默认匹配串以外的标题（如 `钉钉`、`2026-12-10直播答疑.mp4`）不在关闭范围内。

## 不做

- 不实现真实录制（用注入的 recorder 假实现）；不做回放补录；不改 Windows `run_monitor` 与退出码语义。
