# 05 Linux 历史回放批量补录（去重、状态、断点恢复）

Status: done
Blocked by: 03, 04

## What to build

新增 `src/dingtalk_live_recorder/linux/state.py` 与 `src/dingtalk_live_recorder/linux/backfill.py`，并在 `linux/app.py` 增加 `--backfill` 入口（`run_linux_application(config, mode="backfill")`），实现群文件面板里的回放批量补录。

- `BackfillState`：读写 `<output_dir>/.linux-backfill-state.json`（schema 见 spec），临时文件 + `os.replace` 原子写；`mark(key, status, output=None, error="")`；`is_done(key, path)` 需要文件存在且 `ffprobe` 可读。
- 恢复：加载时把 `recording` 改回 `pending`；`done` 但文件不存在/不可读改回 `pending`；删除输出目录下所有 `*.part.mkv`（只处理该 state 记录的条目）并重录。
- `ReplayBackfill.run()`：
  1. 进目标群（`replay.group`），点 `文件` 页签；`replay.folders`（为空时取兼容字段 `replay.folder`）非空时依次点开同名文件夹（找不到则记 ERROR 并结束，不改状态）。
  2. 从上到下收集可见 `.mp4`（`name_pattern` 过滤），文件名为去重键的一部分。
  3. 逐条：已 done 跳过；点击文件 → 等播放窗口（标题以 `.mp4` 结尾）→ `LinuxLiveRecorder.record()` 录到结束 → 关闭播放窗口 → 记 `done`；异常记 `failed` 并继续下一条。
  4. 播放结束判定：录制前先确认起始位置，读不出起始进度时最多重试 3 次，仍无法确认则当前条记 `failed`（不写 `done`、不进入 idle 兜底）；开始录制后 OCR 播放器左下角 `当前 / 总时长`，当前 ≥ 总时长或连续 `end_idle_seconds` 秒文本不变即结束；再叠加「总时长 + 2 分钟」硬超时；只有已观察到正常推进后，OCR 读不出时长时才允许 idle 兜底并记 WARNING。
  5. 列表滚动：当前可见条目处理完后向下滚动再收集，直到没有新文件名或达到 `max_recordings_per_run`（0 不限）。
  6. 全部结束输出汇总（成功/跳过/失败条数与文件名），退出码 0；一条都没处理且发生页面错误时退出 1。
- 命名：`群名_回放_<文件名去扩展名>_<YYYYMMDD_HHMMSS>.mkv`，非法字符替换为 `_`。

## 验收项

- [x] `BackfillState` 保存后重新加载内容一致；写入使用临时文件替换（测试断言目录里没有残留临时文件），并发写不会产生半截 JSON。
- [x] 恢复：状态里 `recording` 的条目重新加载后变 `pending`；`done` 但输出被删除的条目变 `pending`；有 `*.part.mkv` 的条目录制前被清理。
- [x] 去重：同一群里同名文件第二次运行直接跳过（不调用 recorder）；不同群同名文件各录一次。
- [x] 假 UI/OCR 场景：列表有 3 个 `.mp4`，其中 1 个已 done → 只录制 2 个；`name_pattern="直播答疑"` 时只处理匹配项。
- [x] 播放结束判定：OCR 序列 `00:10 / 00:30`…`00:30 / 00:30` 在到达总时长时停止；文本连续 10 秒不变（`end_idle_seconds=10`）也停止；读不出起始进度时最多重试 3 次，仍无法确认则记 `failed`（不写 `done`、不进入 idle 兜底）；只有已观察到正常推进后，时长读不出才按 idle 停止并产生 WARNING。
- [x] 单条录制抛错 → 该条写 `failed` 且带异常文本，后续条目继续；整批结束后 state 与汇总一致。
- [x] `replay.folder` 找不到 → 不点击任何文件、不改状态、退出码 1；`max_recordings_per_run=1` 时只处理第一条。
- [x] 补录不修改正在录制的直播状态，也不关闭用户正在播放的窗口以外的窗口；只关自己打开的播放窗。

## 不做

- 不下载原始 `.mp4`；不做直播与补录同时运行；不改直播录制参数；不做跨群并行补录（串行）。
