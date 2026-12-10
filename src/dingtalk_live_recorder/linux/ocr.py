"""Linux OCR：用 MaaFramework 识别调用方传入的图像，返回纯 Python 结果。

控制器是 :class:`CustomController` 的静态实现：截图返回调用方给定的 ndarray，
点击/滑动/按键一律报告成功但不会操作桌面，因此本模块不会触碰用户正在使用的窗口。
导入本模块不建立 X 连接，也不加载模型；模型在 :class:`LinuxOcr` 初始化时加载。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from maa.controller import CustomController
from maa.pipeline import JOCR, JRecognitionType
from maa.resource import Resource
from maa.tasker import Tasker

LOGGER = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[3]
ASSET_ROOT = PROJECT_ROOT / "assets"
OCR_THRESHOLD = 0.3
OCR_ORDER_BY = "Horizontal"
CONTROLLER_UUID = "dingtalk-live-recorder-linux"


class OcrInitializationError(RuntimeError):
    """OCR 资源或 Tasker 初始化失败。"""


@dataclass(frozen=True)
class OcrItem:
    text: str
    box: tuple[int, int, int, int]  # x, y, w, h


class _StaticController(CustomController):
    """不操作桌面的控制器：截图返回 :attr:`image`，其余输入动作直接成功。"""

    def __init__(self, image: np.ndarray | None = None) -> None:
        self.image = (
            image if image is not None else np.zeros((1, 1, 3), dtype=np.uint8)
        )
        super().__init__()

    def connect(self) -> bool:
        return True

    def request_uuid(self) -> str:
        return CONTROLLER_UUID

    def start_app(self, intent: str) -> bool:
        return True

    def stop_app(self, intent: str) -> bool:
        return True

    def screencap(self) -> np.ndarray:
        return self.image

    def click(self, x: int, y: int) -> bool:
        return True

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration: int) -> bool:
        return True

    def touch_down(self, contact: int, x: int, y: int, pressure: int) -> bool:
        return True

    def touch_move(self, contact: int, x: int, y: int, pressure: int) -> bool:
        return True

    def touch_up(self, contact: int) -> bool:
        return True

    def click_key(self, keycode: int) -> bool:
        return True

    def input_text(self, text: str) -> bool:
        return True

    def key_down(self, keycode: int) -> bool:
        return True

    def key_up(self, keycode: int) -> bool:
        return True


class LinuxOcr:
    """加载仓库自带 OCR 模型，对传入图像执行识别。"""

    def __init__(self, asset_root: Path | None = None) -> None:
        bundle = (asset_root or ASSET_ROOT) / "resource"
        self._controller: _StaticController | None = None
        self._resource: Resource | None = None
        self._tasker: Tasker | None = None
        try:
            controller = _StaticController()
            resource = Resource()
            if not resource.post_bundle(bundle).wait().status.succeeded:
                raise OcrInitializationError(f"MaaFramework 资源加载失败: {bundle}")
            tasker = Tasker()
            if not tasker.bind(resource, controller) or not tasker.inited:
                raise OcrInitializationError("OCR Tasker 初始化失败")
        except OcrInitializationError:
            raise
        except Exception as error:
            raise OcrInitializationError(f"OCR 初始化失败: {error}") from error
        self._controller = controller
        self._resource = resource
        self._tasker = tasker

    def recognize(
        self,
        image: np.ndarray,
        roi: tuple[int, int, int, int],
        expected: list[str],
    ) -> list[OcrItem]:
        """识别 ROI 内的全部文字；``expected`` 只作加权，不丢弃未命中项。"""
        if self._tasker is None or self._controller is None:
            raise RuntimeError("LinuxOcr 已关闭")
        self._controller.image = image
        job = self._tasker.post_recognition(
            JRecognitionType.OCR,
            JOCR(
                expected=expected,
                roi=roi,
                threshold=OCR_THRESHOLD,
                order_by=OCR_ORDER_BY,
            ),
            image,
        ).wait()
        detail = job.get()
        if detail is None:
            raise RuntimeError("OCR 识别任务结果为空")
        for node in detail.nodes:
            if node.recognition is None:
                continue
            return [
                OcrItem(
                    text=result.text,
                    box=(
                        int(result.box[0]),
                        int(result.box[1]),
                        int(result.box[2]),
                        int(result.box[3]),
                    ),
                )
                for result in node.recognition.all_results
            ]
        raise RuntimeError("OCR 未返回识别结果")

    def close(self) -> None:
        """停止并释放 Tasker；可重复调用。"""
        tasker, self._tasker = self._tasker, None
        if tasker is not None:
            try:
                tasker.post_stop().wait()
            except Exception:  # 停止失败不应阻塞退出
                LOGGER.warning("停止 OCR Tasker 失败", exc_info=True)
        self._resource = None
        self._controller = None
