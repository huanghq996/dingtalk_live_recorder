"""平台无关的视频编码器选择：NVENC 探测、编码器选择与编码参数。

Windows 的 :mod:`dingtalk_live_recorder.recorder` 与 Linux 的
:mod:`dingtalk_live_recorder.linux.recorder` 共用这些纯函数。
导入本模块不触碰任何平台专用依赖。
"""

from __future__ import annotations

import logging
import subprocess
from collections.abc import Callable

LOGGER = logging.getLogger(__name__)
SOFTWARE_VIDEO_CODEC = "libx264"
NVIDIA_VIDEO_CODEC = "h264_nvenc"
AUTO_VIDEO_ENCODER = "auto"
VIDEO_CRF = 24
NVIDIA_VIDEO_CQ = 24
VIDEO_ENCODER_PROBE_TIMEOUT_SECONDS = 10


def probe_nvidia_video_encoder(ffmpeg: str) -> str | None:
    """探测 NVENC：可用返回 None，不可用返回原因文本。"""
    try:
        result = subprocess.run(
            [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=c=black:s=16x16:r=1:d=0.1",
                "-frames:v",
                "1",
                "-c:v",
                NVIDIA_VIDEO_CODEC,
                "-f",
                "null",
                "-",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=VIDEO_ENCODER_PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except OSError as error:
        return str(error)
    except subprocess.TimeoutExpired:
        return f"编码器检测超过 {VIDEO_ENCODER_PROBE_TIMEOUT_SECONDS} 秒"

    if result.returncode == 0:
        return None
    return result.stderr.strip().replace("\n", " | ") or f"退出码: {result.returncode}"


def select_video_codec(
    ffmpeg: str,
    video_encoder: str,
    probe: Callable[[str], str | None] | None = None,
) -> str:
    """选择视频编码器；``probe`` 供调用方注入（默认用本模块的 NVENC 探测）。"""
    if video_encoder == SOFTWARE_VIDEO_CODEC:
        return SOFTWARE_VIDEO_CODEC
    if video_encoder not in {AUTO_VIDEO_ENCODER, NVIDIA_VIDEO_CODEC}:
        raise ValueError(f"不支持的视频编码器: {video_encoder}")

    unavailable_reason = (probe or probe_nvidia_video_encoder)(ffmpeg)
    if unavailable_reason is None:
        LOGGER.info("使用 NVIDIA GPU 视频编码器: %s", NVIDIA_VIDEO_CODEC)
        return NVIDIA_VIDEO_CODEC
    if video_encoder == AUTO_VIDEO_ENCODER:
        LOGGER.warning(
            "NVIDIA GPU 视频编码器不可用，回退到 %s: %s",
            SOFTWARE_VIDEO_CODEC,
            unavailable_reason,
        )
        return SOFTWARE_VIDEO_CODEC
    raise RuntimeError(f"NVIDIA GPU 视频编码器不可用: {unavailable_reason}")


def video_codec_args(video_codec: str) -> list[str]:
    if video_codec == SOFTWARE_VIDEO_CODEC:
        return ["-preset", "fast", "-crf", str(VIDEO_CRF)]
    if video_codec == NVIDIA_VIDEO_CODEC:
        return [
            "-preset",
            "p5",
            "-tune",
            "hq",
            "-rc",
            "vbr",
            "-cq",
            str(NVIDIA_VIDEO_CQ),
            "-b:v",
            "0",
        ]
    raise ValueError(f"不支持的视频编码器: {video_codec}")
