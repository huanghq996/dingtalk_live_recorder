# 02 Linux OCR 适配与界面判定

Status: done
Blocked by: 01

## What to build

新增 `src/dingtalk_live_recorder/linux/ocr.py` 与 `src/dingtalk_live_recorder/linux/ui.py`，把 MaaFramework 识别封装成纯 Python 结果，并实现 spec 里的界面判定纯函数。

- `LinuxOcr`：`maafw` 的 `Resource` 加载 `assets/resource`，`Tasker` 绑定一个 `CustomController` 子类（截图直接返回调用方传入的 ndarray，点击/滑动/按键返回成功，不真正操作桌面）。`recognize(image, roi, expected)` 调用 `tasker.post_recognition(JRecognitionType.OCR, JOCR(...))`，阈值 0.3，返回 `list[OcrItem]`（保留全部结果，不按 `expected` 丢弃）。`close()` 停 tasker 并释放。
- `ui.py`：实现 spec 列出的 7 个纯函数，语义与 Windows 同名函数一致，唯一差异是锚点容错：
  - 同时识别到「消息」「未读」且同一行 → 按 Windows 的 `find_anchor_pair` 规则成对；
  - 只有「未读」（现场就是这样）→ 用包含它的那一行作锚点，左边界取同一行更靠左的文本最小 x（如时间/日期），没有就用锚点 x 减锚点宽，右边界取锚点右缘；
  - 完全没有锚点 → 抛 `ConversationListNotFoundError`。
- 会话 ROI 从锚点行下方开始（top 不变），保证群列表完整；banner ROI 从会话 ROI 右侧起，高度为 `min(图像高, max(180, 图像高//3))`，越界时抛 `RuntimeError`（与 Windows 文案一致）。
- 文字归一化继续用 `re.sub(r"\s+", "", text)`；`find_target` 先取完全匹配，无完全匹配时再按前缀匹配取最右候选（同屏「小品种」与「小品种师生」时选完全匹配的「小品种」，不误点后者）；`find_live_banner` 取含「正在直播」的最上候选；`find_live_marker` 取以「直播」开头且不含「正在直播」的最上候选；新增 `find_room_full`（含「人数已满」任意位置）。

## 验收项

- [x] 用 PIL + 本机 CJK 字体在内存渲染的测试图（不提交真实截图）上，`LinuxOcr.recognize` 能识别出 `未读 1`、`正在直播`、`直播已结束`、`人数已满` 这几类文字，返回的 `OcrItem.box` 落在渲染位置附近（±8px）。
- [x] 只有「未读」没有「消息」的图，`find_anchor_pair`/`build_conversation_roi` 能给出覆盖群列表的 ROI；两者都没有时抛 `ConversationListNotFoundError`。
- [x] `find_live_banner` 对「正在直播」返回最上候选，对「直播已结束」返回 `None`；`find_end_marker` 认「直播 已 结束」（带空格）并返回其 box。
- [x] `find_room_full` 认「直播间人数已满」「人数已满，请稍后再试」，对普通文案返回 `None`。
- [x] `find_target` 群名完全匹配优先；无完全匹配时前缀候选取最右；都不存在返回 `None`。同屏出现「小品种」与更右侧的「小品种师生」时选完全匹配的「小品种」，不误选右侧文字。
- [x] `build_banner_roi` 在会话 ROI 右侧越界时抛错，正常输入返回的 ROI 不超出图像边界。
- [x] OCR 无法初始化（缺模型/加载失败）时抛 `OcrInitializationError`，`close()` 幂等。
- [x] 新增测试在无 DISPLAY 的机器上全部通过（只依赖 PIL 渲染与假图像，不建立 X 连接）。

## 不做

- 不做点击、扫描循环、录制、补录；不修改 OCR 模型文件与阈值；不改 Windows 识别逻辑。
