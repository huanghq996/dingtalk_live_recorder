"""Linux 界面判定：只吃 OCR 结果，不碰 X 连接，可在无显示器机器上测试。

函数语义与 Windows 同名实现一致（``dingtalk.find_anchor_pair`` 等），唯一差异是
锚点容错：Linux 现场只识别到「未读」而没有「消息」，此时用「未读」所在行作锚点。
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from .ocr import OcrItem

ANCHOR_TEXT_PATTERN = re.compile(r"(?P<label>消息|未读)\d*")
LIVE_BANNER_TEXT = "正在直播"
LIVE_MARKER_PREFIX = "直播"
END_TEXT = "直播已结束"
ROOM_FULL_TEXT = "人数已满"


class ConversationListNotFoundError(RuntimeError):
    """没有识别到可用的「消息/未读」锚点。"""


def normalize_text(text: str) -> str:
    return re.sub(r"\s+", "", text)


def _center_y(item: OcrItem) -> int:
    return item.box[1] + item.box[3] // 2


def _center_x(item: OcrItem) -> int:
    return item.box[0] + item.box[2] // 2


def _same_row(item: OcrItem, anchor: OcrItem) -> bool:
    _, item_y, _, item_height = item.box
    _, anchor_y, _, anchor_height = anchor.box
    return item_y < anchor_y + anchor_height and item_y + item_height > anchor_y


def find_anchor_pair(
    items: Iterable[OcrItem],
    image_width: int,
    image_height: int,
) -> tuple[OcrItem, OcrItem] | OcrItem:
    """返回 (消息, 未读) 成对结果；只有「未读」时返回该「未读」项。"""
    del image_width, image_height  # 锚点定位不依赖图像尺寸，保留签名与调用方对齐
    results = list(items)
    anchors: list[tuple[str, OcrItem]] = []
    for item in results:
        match = ANCHOR_TEXT_PATTERN.fullmatch(normalize_text(item.text))
        if match is not None:
            anchors.append((match.group("label"), item))

    messages = [item for label, item in anchors if label == "消息"]
    unread = [item for label, item in anchors if label == "未读"]

    candidates: list[tuple[int, int, OcrItem, OcrItem]] = []
    for message in messages:
        _, message_y, _, message_height = message.box
        for unread_button in unread:
            _, unread_y, _, unread_height = unread_button.box
            if _center_x(unread_button) <= _center_x(message):
                continue
            vertical_distance = abs(_center_y(message) - _center_y(unread_button))
            if vertical_distance <= max(message_height, unread_height):
                candidates.append((vertical_distance, message_y, message, unread_button))
    if candidates:
        _, _, message, unread_button = min(candidates, key=lambda item: item[:2])
        return message, unread_button

    if not unread:
        found = ", ".join(f"{item.text!r}@{item.box}" for item in results)
        raise ConversationListNotFoundError(f"未识别到会话列表锚点；OCR 结果: {found}")

    # 现场只识别到「未读」：取最上（其次最左）的未读项作为锚点行。
    return min(unread, key=lambda item: (item.box[1], item.box[0]))


def build_conversation_roi(
    anchor: tuple[OcrItem, OcrItem] | OcrItem,
    items: Iterable[OcrItem],
    image_width: int,
    image_height: int,
) -> tuple[int, int, int, int]:
    if isinstance(anchor, tuple):
        message, unread_button = anchor
        message_x, message_y, message_width, message_height = message.box
        unread_x, unread_y, unread_width, unread_height = unread_button.box
        horizontal_gap = _center_x(unread_button) - _center_x(message)
        button_height = max(message_height, unread_height)
        left = max(0, message_x - horizontal_gap)
        right = min(image_width, unread_x + unread_width + horizontal_gap * 2)
        top = min(
            image_height,
            max(message_y + message_height, unread_y + unread_height) + button_height,
        )
        if right <= left or top >= image_height:
            raise RuntimeError("根据消息锚点计算出的会话列表区域无效")
        return left, top, right - left, image_height - top

    anchor_x, anchor_y, anchor_width, anchor_height = anchor.box
    left_candidates = [
        item.box[0]
        for item in items
        if item is not anchor and _same_row(item, anchor) and item.box[0] < anchor_x
    ]
    left = min(left_candidates) if left_candidates else anchor_x - anchor_width
    left = max(0, left)
    right = min(image_width, anchor_x + anchor_width)
    top = min(image_height, anchor_y + anchor_height)
    if right <= left or top >= image_height:
        raise RuntimeError("根据未读锚点计算出的会话列表区域无效")
    return left, top, right - left, image_height - top


def build_banner_roi(
    conversation_roi: tuple[int, int, int, int],
    image_width: int,
    image_height: int,
) -> tuple[int, int, int, int]:
    left = conversation_roi[0] + conversation_roi[2]
    if left >= image_width:
        raise RuntimeError("会话主面板区域无效")
    return left, 0, image_width - left, min(image_height, max(180, image_height // 3))


def find_target(items: Iterable[OcrItem], group_name: str) -> OcrItem | None:
    """先取 normalize 后完全相等的候选，再退回前缀匹配（仍取最右）。

    现场同时出现群名「小品种」和 tag/头像文字「小品种师生」，只按前缀取最右会点错。
    """
    normalized_name = normalize_text(group_name)
    results = list(items)
    exact = [
        item for item in results if normalize_text(item.text) == normalized_name
    ]
    candidates = exact or [
        item
        for item in results
        if normalize_text(item.text).startswith(normalized_name)
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda item: item.box[0])


def find_live_banner(items: Iterable[OcrItem]) -> OcrItem | None:
    candidates = [item for item in items if LIVE_BANNER_TEXT in normalize_text(item.text)]
    if not candidates:
        return None
    return min(candidates, key=lambda item: item.box[1])


def find_live_marker(items: Iterable[OcrItem]) -> OcrItem | None:
    candidates = [
        item
        for item in items
        if normalize_text(item.text).startswith(LIVE_MARKER_PREFIX)
        and LIVE_BANNER_TEXT not in normalize_text(item.text)
    ]
    if not candidates:
        return None
    return min(candidates, key=lambda item: item.box[1])


def find_end_marker(items: Iterable[OcrItem]) -> OcrItem | None:
    candidates = [item for item in items if END_TEXT in normalize_text(item.text)]
    if not candidates:
        return None
    return min(candidates, key=lambda item: item.box[1])


def find_room_full(items: Iterable[OcrItem]) -> OcrItem | None:
    candidates = [
        item for item in items if ROOM_FULL_TEXT in normalize_text(item.text)
    ]
    if not candidates:
        return None
    return min(candidates, key=lambda item: item.box[1])
