"""Linux OCR 与界面判定测试：用 PIL 现场渲染中文图，不依赖 X 与真实截图。"""

from __future__ import annotations

import os
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFont

from dingtalk_live_recorder.linux import ui
from dingtalk_live_recorder.linux.ocr import (
    ASSET_ROOT,
    LinuxOcr,
    OcrInitializationError,
    OcrItem,
)

FONT_CANDIDATES = (
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Medium.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
)
FONT_SIZE = 30
BOX_TOLERANCE = 8
MODEL_FILES = (
    ASSET_ROOT / "resource" / "model" / "ocr" / "det.onnx",
    ASSET_ROOT / "resource" / "model" / "ocr" / "rec.onnx",
    ASSET_ROOT / "resource" / "model" / "ocr" / "keys.txt",
)


def _font_path() -> str:
    for candidate in FONT_CANDIDATES:
        if Path(candidate).is_file():
            return candidate
    pytest.skip("本机没有可用的 CJK 字体")


def _font() -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(_font_path(), FONT_SIZE, index=0)


def _render(lines: list[tuple[str, int, int]]) -> tuple[np.ndarray, int, int, dict[str, tuple[int, int]]]:
    """在白色背景上按 (文字, x, y) 渲染，返回 BGR 数组、尺寸与文字墨迹中心。"""
    image = Image.new("RGB", (1000, 800), "white")
    draw = ImageDraw.Draw(image)
    font = _font()
    ink_centers = {}
    for text, x, y in lines:
        draw.text((x, y), text, font=font, fill="black")
        ink_left, ink_top, ink_right, ink_bottom = draw.textbbox((x, y), text, font=font)
        ink_centers[text] = ((ink_left + ink_right) // 2, (ink_top + ink_bottom) // 2)
    return np.array(image)[:, :, ::-1].copy(), image.width, image.height, ink_centers


@pytest.fixture(scope="module")
def ocr():
    missing = [str(path) for path in MODEL_FILES if not path.is_file()]
    if missing:
        pytest.skip(f"缺少 OCR 模型文件: {', '.join(missing)}")
    _font_path()  # 无 CJK 字体时整体跳过
    saved_display = os.environ.pop("DISPLAY", None)
    instance = LinuxOcr()
    try:
        yield instance
    finally:
        instance.close()
        if saved_display is not None:
            os.environ["DISPLAY"] = saved_display


def _recognize_all(ocr: LinuxOcr, image: np.ndarray, expected: list[str]) -> list[OcrItem]:
    height, width = image.shape[:2]
    return ocr.recognize(image, (0, 0, width, height), expected)


def _find_containing(items: list[OcrItem], text: str) -> OcrItem:
    for item in items:
        if text in ui.normalize_text(item.text):
            return item
    raise AssertionError(
        f"未识别到 {text!r}；OCR 结果: {[(item.text, item.box) for item in items]}"
    )


# 验收 1：PIL 渲染的中文文字能被识别，box 落在渲染位置 ±8px。


def test_recognize_rendered_texts(ocr: LinuxOcr) -> None:
    positions = {
        "未读 1": (500, 30),
        "正在直播": (100, 120),
        "直播已结束": (100, 220),
        "人数已满": (100, 320),
    }
    image, _, _, ink_centers = _render(
        [(text, x, y) for text, (x, y) in positions.items()]
    )
    items = _recognize_all(ocr, image, list(positions))

    for text in positions:
        rendered_x, rendered_y = ink_centers[text]
        item = _find_containing(items, ui.normalize_text(text))
        detected_x = item.box[0] + item.box[2] // 2
        detected_y = item.box[1] + item.box[3] // 2
        assert abs(detected_x - rendered_x) <= BOX_TOLERANCE, (text, item.box)
        assert abs(detected_y - rendered_y) <= BOX_TOLERANCE, (text, item.box)


# 验收 2：只有「未读」时锚点行给出覆盖群列表的 ROI；完全没有锚点时抛错。


def test_unread_only_anchor_builds_conversation_roi(ocr: LinuxOcr) -> None:
    image, width, height, _ = _render(
        [
            ("21:00", 10, 25),
            ("未读 1", 500, 30),
            ("公司群", 120, 150),
            ("小品种", 120, 240),
        ]
    )
    items = _recognize_all(ocr, image, ["未读"])

    anchor = ui.find_anchor_pair(items, width, height)
    assert isinstance(anchor, OcrItem)
    assert "未读" in ui.normalize_text(anchor.text)

    roi = ui.build_conversation_roi(anchor, items, width, height)
    left, top, roi_width, roi_height = roi
    assert top >= anchor.box[1] + anchor.box[3]

    for name in ("公司群", "小品种"):
        group = ui.find_target(items, name)
        assert group is not None
        group_center_x = group.box[0] + group.box[2] // 2
        group_center_y = group.box[1] + group.box[3] // 2
        assert left <= group_center_x <= left + roi_width, (name, roi)
        assert top <= group_center_y <= top + roi_height, (name, roi)


def test_missing_anchor_raises(ocr: LinuxOcr) -> None:
    image, width, height, _ = _render([("公司群", 120, 150), ("小品种", 120, 240)])
    items = _recognize_all(ocr, image, ["消息", "未读"])

    with pytest.raises(ui.ConversationListNotFoundError):
        ui.find_anchor_pair(items, width, height)


# 验收 3：直播横幅取最上候选；结束标记认带空格的文案。


def test_find_live_banner_topmost() -> None:
    items = [
        OcrItem("直播回放", (10, 420, 80, 26)),
        OcrItem("正在直播", (10, 210, 96, 28)),
        OcrItem("正在直播 · 回放", (10, 120, 140, 28)),
    ]
    banner = ui.find_live_banner(items)
    assert banner is not None
    assert banner.box[1] == 120


def test_find_live_banner_ignores_finished() -> None:
    items = [OcrItem("直播已结束", (10, 210, 120, 28))]
    assert ui.find_live_banner(items) is None


def test_find_end_marker_with_spaces() -> None:
    marker = OcrItem("直播 已 结束", (10, 400, 130, 30))
    found = ui.find_end_marker([OcrItem("直播窗口", (10, 100, 80, 30)), marker])
    assert found is marker
    assert found.box == (10, 400, 130, 30)


# 验收 4：人数已满识别。


@pytest.mark.parametrize(
    "text",
    ["直播间人数已满", "人数已满，请稍后再试"],
)
def test_find_room_full_matches(text: str) -> None:
    item = OcrItem(text, (10, 200, 200, 30))
    assert ui.find_room_full([item]) is item


def test_find_room_full_ignores_normal_text() -> None:
    items = [OcrItem("直播间剩余 5 个名额", (10, 200, 220, 30)), OcrItem("直播未满", (10, 260, 100, 30))]
    assert ui.find_room_full(items) is None


# 验收 5：find_target 完全匹配优先，其次前缀匹配并取最右候选。


def test_find_target_prefers_exact_then_rightmost_prefix() -> None:
    left_column = OcrItem("公司群", (120, 300, 99, 30))
    right_column = OcrItem("公司群 2", (700, 200, 110, 30))
    items = [left_column, right_column, OcrItem("小品种", (50, 100, 90, 30))]
    assert ui.find_target(items, "公司群") is left_column
    assert ui.find_target(items, "公司") is right_column
    assert ui.find_target(items, "不存在的群") is None


def test_find_target_exact_group_beats_longer_tag_on_same_screen() -> None:
    # 真实现场：群名「小品种」与 tag/头像文字「小品种师生」同屏，tag 在更右侧。
    group = OcrItem("小品种", (348, 55, 42, 16))
    tag = OcrItem("小品种师生", (401, 45, 101, 22))
    assert ui.find_target([tag, group], "小品种") is group
    assert ui.find_target([tag], "小品种") is tag


# 验收 6：banner ROI 越界与边界。


def test_build_banner_roi_normal() -> None:
    roi = ui.build_banner_roi((0, 120, 500, 600), 1000, 800)
    assert roi == (500, 0, 500, 266)
    left, top, width, height = roi
    assert left + width <= 1000
    assert top + height <= 800


def test_build_banner_roi_out_of_bounds() -> None:
    with pytest.raises(RuntimeError):
        ui.build_banner_roi((600, 100, 400, 600), 1000, 800)


# 验收 7：初始化失败与 close 幂等。


def test_initialization_failure_raises(tmp_path: Path) -> None:
    with pytest.raises(OcrInitializationError):
        LinuxOcr(asset_root=tmp_path)


def test_close_is_idempotent() -> None:
    _font_path()
    instance = LinuxOcr()
    instance.close()
    instance.close()
    with pytest.raises(RuntimeError):
        instance.recognize(np.zeros((20, 20, 3), dtype=np.uint8), (0, 0, 20, 20), [])


# 验收 8：无 DISPLAY 也能运行（模块 fixture 已移除 DISPLAY，此处显式断言）。


def test_recognize_without_display(ocr: LinuxOcr) -> None:
    assert "DISPLAY" not in os.environ
    image, _, _, _ = _render([("正在直播", 100, 100)])
    items = _recognize_all(ocr, image, ["正在直播"])
    assert ui.find_live_banner(items) is not None
