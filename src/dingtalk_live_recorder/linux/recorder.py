"""Linux 直播录制：ffmpeg 抓取 X11 窗口 + Pulse 混音，直接封装为 MKV。

录制期间不逐帧经过 Python：视频由 ffmpeg 的 ``x11grab`` 抓取，音频来自 Pulse
monitor 源。Python 只负责每秒检查窗口状态、每 2 秒用 OCR 查「直播已结束」，
并在停止条件命中时给 ffmpeg 发 SIGINT。
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import signal
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Protocol

import numpy as np

from ..encoding import (
    AUTO_VIDEO_ENCODER,
    probe_nvidia_video_encoder,
    select_video_codec,
    video_codec_args,
)
from . import ui, x11

LOGGER = logging.getLogger(__name__)
WINDOW_WIDTH = 1280
WINDOW_HEIGHT = 720
FRAME_RATE = 30
VIDEO_PROFILE = "high"
VIDEO_LEVEL = "4.0"
VIDEO_PIX_FMT = "yuv420p"
VIDEO_KEYFRAME_INTERVAL = FRAME_RATE * 2
AUDIO_CODEC = "aac"
AUDIO_BITRATE = "128k"
AUDIO_SAMPLE_RATE = 48000
VIDEO_FILTER = (
    f"scale={WINDOW_WIDTH}:{WINDOW_HEIGHT}:force_original_aspect_ratio=decrease,"
    f"pad={WINDOW_WIDTH}:{WINDOW_HEIGHT}:(ow-iw)/2:(oh-ih)/2"
)
AUDIO_FILTER = "loudnorm=I=-16:TP=-1.5:LRA=11,aresample=async=1:first_pts=0"
POLL_INTERVAL_SECONDS = 1.0
OCR_INTERVAL_SECONDS = 2.0
FFMPEG_STOP_TIMEOUT_SECONDS = 30
FFMPEG_TERMINATE_TIMEOUT_SECONDS = 5
AUDIO_PROBE_TIMEOUT_SECONDS = 10
AUDIO_PROBE_DURATION_SECONDS = 0.3
AUDIO_VOLUME_TIMEOUT_SECONDS = 120
AUDIO_SILENCE_MEAN_VOLUME_DB = -80.0
MEAN_VOLUME_PATTERN = re.compile(r"mean_volume:\s*(-?(?:\d+(?:\.\d+)?|inf))\s*dB")
SINK_DISCOVERY_TIMEOUT_SECONDS = 10
AUTO_AUDIO_SOURCE = "auto"
AUTO_NULL_MONITOR = "auto_null.monitor"
LOG_TAIL_LINES = 10


class AudioSourceError(RuntimeError):
    """没有可用的系统音频源。"""


class RecordingError(RuntimeError):
    """ffmpeg 无法启动。"""


class WindowResizedError(RuntimeError):
    """录制期间直播窗口尺寸变化，录制文件按失败保留。"""

    def __init__(
        self,
        window_id: int,
        previous: tuple[int, int],
        current: tuple[int, int],
    ) -> None:
        self.window_id = window_id
        self.previous_size = previous
        self.current_size = current
        super().__init__(
            f"直播窗口尺寸变化: window=0x{window_id:x}, "
            f"{previous[0]}x{previous[1]} -> {current[0]}x{current[1]}"
        )


class RecordingVerificationError(RuntimeError):
    """ffprobe 校验失败；``.part.mkv`` 保留供排查。"""


class RecordingAudioSilentError(RuntimeError):
    """录制音频整体静音；文件保留供排查，不记为完成。"""


class EndDetector(Protocol):
    """OCR 结束检测的最小接口（真实实现为 :class:`LinuxOcr`）。"""

    def recognize(
        self,
        image: np.ndarray,
        roi: tuple[int, int, int, int],
        expected: list[str],
    ) -> list[ui.OcrItem]: ...

    def close(self) -> None: ...


def safe_filename(value: str) -> str:
    """把 Windows/X11 文件名非法字符替换为 ``_``，空结果回退到「直播」。"""
    cleaned = "".join(
        "_" if character in '<>:"/\\|?*' else character for character in value
    )
    cleaned = cleaned.strip(" .")
    return cleaned or "直播"


def plan_output_path(
    output_dir: Path,
    output_stem: str,
    *,
    now: datetime | None = None,
) -> Path:
    """按 ``<清洗后的 stem>_<秒级时间戳>.mkv`` 生成最终输出路径。"""
    timestamp = (now or datetime.now()).strftime("%Y%m%d_%H%M%S")
    return Path(output_dir) / f"{safe_filename(output_stem)}_{timestamp}.mkv"


def part_path_for(final_path: Path) -> Path:
    """同一 stem 的 ``.part.mkv`` 路径。"""
    final_path = Path(final_path)
    return final_path.with_name(f"{final_path.stem}.part.mkv")


def build_record_command(
    ffmpeg: str,
    window_id: int,
    display: str,
    audio_source: str,
    output_path: Path,
    video_codec: str,
    *,
    video_input: Sequence[str] | None = None,
    audio_input: Sequence[str] | None = None,
) -> list[str]:
    """构造录制命令；``video_input``/``audio_input`` 供测试换成 lavfi 合成输入。"""
    video_arguments = list(
        video_input
        or [
            "-f",
            "x11grab",
            "-window_id",
            f"0x{window_id:x}",
            "-framerate",
            str(FRAME_RATE),
            "-i",
            display,
        ]
    )
    audio_arguments = list(audio_input or ["-f", "pulse", "-i", audio_source])
    return [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "warning",
        "-nostats",
        "-y",
        *video_arguments,
        *audio_arguments,
        "-vf",
        VIDEO_FILTER,
        "-c:v",
        video_codec,
        *video_codec_args(video_codec),
        "-profile:v",
        VIDEO_PROFILE,
        "-level:v",
        VIDEO_LEVEL,
        "-pix_fmt",
        VIDEO_PIX_FMT,
        "-g",
        str(VIDEO_KEYFRAME_INTERVAL),
        "-af",
        AUDIO_FILTER,
        "-c:a",
        AUDIO_CODEC,
        "-b:a",
        AUDIO_BITRATE,
        "-ar",
        str(AUDIO_SAMPLE_RATE),
        "-f",
        "matroska",
        str(output_path),
    ]


def _pactl_default_sink() -> str | None:
    try:
        result = subprocess.run(
            ["pactl", "get-default-sink"],
            capture_output=True,
            text=True,
            timeout=SINK_DISCOVERY_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    name = result.stdout.strip()
    return name or None


def _pw_dump_default_sink() -> str | None:
    try:
        result = subprocess.run(
            ["pw-dump"],
            capture_output=True,
            text=True,
            timeout=SINK_DISCOVERY_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    try:
        nodes = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(nodes, list):
        return None
    for node in nodes:
        if not isinstance(node, Mapping):
            continue
        entries = node.get("metadata")
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            if entry.get("key") != "default.audio.sink":
                continue
            value = entry.get("value")
            name = value.get("name") if isinstance(value, Mapping) else value
            if isinstance(name, str) and name:
                return name
    return None


def default_sink_monitor() -> str | None:
    """默认 sink 的 monitor 音源名；pactl 与 pw-dump 都拿不到时返回 None。"""
    name = _pactl_default_sink() or _pw_dump_default_sink()
    return f"{name}.monitor" if name else None


def audio_source_candidates() -> list[str]:
    """``auto`` 时依次尝试的音源：auto_null.monitor、默认 sink 的 monitor。"""
    candidates = [AUTO_NULL_MONITOR]
    monitor = default_sink_monitor()
    if monitor and monitor not in candidates:
        candidates.append(monitor)
    return candidates


def probe_audio_source(ffmpeg: str, source: str) -> bool:
    """用 0.3 秒静默抓取确认音源可用；不写文件、不碰窗口。"""
    try:
        result = subprocess.run(
            [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "pulse",
                "-i",
                source,
                "-t",
                str(AUDIO_PROBE_DURATION_SECONDS),
                "-f",
                "null",
                "-",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=AUDIO_PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def open_end_detector() -> EndDetector | None:
    """尝试建立 OCR 结束检测；失败时返回 None，调用方降级为仅窗口检测。"""
    try:
        from .ocr import LinuxOcr

        return LinuxOcr()
    except Exception as error:  # 模型缺失、依赖损坏等都只降级不中断录制
        LOGGER.warning("OCR 结束检测不可用，降级为仅窗口检测: %s", error)
        return None


def probe_recording(ffprobe: str, output_path: Path) -> dict:
    """校验 h264/aac/1280×720/30fps；不合格抛 RuntimeError。"""
    result = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,codec_name,width,height,r_frame_rate",
            "-show_entries",
            "format=duration,size",
            "-of",
            "json",
            str(output_path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=True,
    )
    detail = json.loads(result.stdout)
    streams = detail.get("streams", [])
    video = next((stream for stream in streams if stream.get("codec_type") == "video"), None)
    audio = next((stream for stream in streams if stream.get("codec_type") == "audio"), None)
    if video is None or audio is None:
        raise RuntimeError("录制文件缺少视频流或音频流")
    if video.get("codec_name") != "h264" or audio.get("codec_name") != AUDIO_CODEC:
        raise RuntimeError(
            f"录制编码异常: video={video.get('codec_name')}, audio={audio.get('codec_name')}"
        )
    if (video.get("width"), video.get("height")) != (WINDOW_WIDTH, WINDOW_HEIGHT):
        raise RuntimeError(f"录制文件分辨率异常: {video.get('width')}x{video.get('height')}")
    if video.get("r_frame_rate") != f"{FRAME_RATE}/1":
        raise RuntimeError(f"录制文件帧率异常: {video.get('r_frame_rate')}")
    return detail


def probe_audio_mean_volume(ffmpeg: str, path: Path) -> float | None:
    """用 ``volumedetect`` 读录制音频平均音量；读不到统计返回 None。

    只解码音频（``-vn``），不重新编码；纯静音时 ffmpeg 输出 ``-91.0 dB``
    或 ``-inf dB``，两者都按静音处理。
    """
    try:
        result = subprocess.run(
            [
                ffmpeg,
                "-hide_banner",
                "-nostdin",
                "-nostats",
                "-loglevel",
                "info",
                "-i",
                str(path),
                "-vn",
                "-af",
                "volumedetect",
                "-f",
                "null",
                "-",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=AUDIO_VOLUME_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        LOGGER.warning("读取录制音频音量失败: %s: %s", path, error)
        return None
    match = MEAN_VOLUME_PATTERN.search(result.stderr)
    if match is None:
        LOGGER.warning("ffmpeg 未返回音频音量统计: %s", path)
        return None
    try:
        return float(match.group(1))
    except ValueError:
        LOGGER.warning("音频音量统计无法解析: %s: %r", path, match.group(1))
        return None


def _log_tail(log_path: Path) -> str:
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    return " | ".join(lines[-LOG_TAIL_LINES:])


class LinuxLiveRecorder:
    def __init__(
        self,
        output_dir: Path,
        video_encoder: str = AUTO_VIDEO_ENCODER,
        audio_source: str = AUTO_AUDIO_SOURCE,
    ) -> None:
        self._output_dir = output_dir
        self._audio_source = audio_source
        self._ffmpeg = _require_program("ffmpeg")
        self._ffprobe = _require_program("ffprobe")
        self._video_codec = select_video_codec(self._ffmpeg, video_encoder)
        self._active_process: subprocess.Popen | None = None

    # -- 公开接口 -----------------------------------------------------------

    def record(
        self,
        window: x11.WindowInfo,
        group_name: str,
        *,
        stop: Callable[[], bool] | None = None,
        output_stem: str | None = None,
        output_path: Path | None = None,
    ) -> Path:
        """录制直播间直到停止条件命中；成功返回最终文件，失败保留 ``.part.mkv``。

        ``output_stem`` 覆盖默认的 ``群名`` 前缀（回放补录用），仍会追加时间戳；
        ``output_path`` 直接指定最终文件（回放补录在录制前写入状态用）。
        """
        display = x11.get_display()
        audio_source = self._resolve_audio_source()
        if output_path is not None:
            final_path = Path(output_path)
        else:
            final_path = plan_output_path(self._output_dir, output_stem or group_name)
        part_path = part_path_for(final_path)
        log_path = part_path.with_name(f"{part_path.name}.ffmpeg.log")
        self._output_dir.mkdir(parents=True, exist_ok=True)
        final_path.parent.mkdir(parents=True, exist_ok=True)

        initial_geometry = x11.window_geometry(window.window_id) or (window.width, window.height)
        command = self._build_command(window, display, audio_source, part_path)
        detector = open_end_detector()
        process: subprocess.Popen | None = None
        resize_error: WindowResizedError | None = None
        interrupted = False
        try:
            with log_path.open("wb") as log_handle:
                process = subprocess.Popen(
                    command,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=log_handle,
                )
                self._active_process = process
                if process.poll() is not None:
                    raise RecordingError(f"FFmpeg 启动失败，退出码: {process.returncode}")
                try:
                    reason = self._monitor(window, process, stop, initial_geometry, detector)
                except KeyboardInterrupt:
                    interrupted = True
                    reason = "收到 Ctrl+C，手动停止录制"
                except WindowResizedError as error:
                    resize_error = error
                    reason = str(error)
                finally:
                    self._stop_process(process)
        finally:
            self._active_process = None
            if detector is not None:
                detector.close()

        LOGGER.info("停止录制: group=%s, reason=%s, file=%s", group_name, reason, part_path)
        if resize_error is not None:
            raise resize_error

        try:
            detail = probe_recording(self._ffprobe, part_path)
        except Exception as error:
            tail = _log_tail(log_path)
            LOGGER.error("录制校验失败，保留 %s: %s", part_path, error)
            if interrupted:
                LOGGER.error(
                    "收到 Ctrl+C 且录制校验失败，保留 %s 与 %s 后退出",
                    part_path,
                    log_path,
                )
                raise KeyboardInterrupt from error
            raise RecordingVerificationError(
                f"录制文件校验失败: {error}; ffmpeg 输出: {tail or '无'}"
            ) from error

        part_path.rename(final_path)
        self._verify_audio(final_path, interrupted)
        log_path.unlink(missing_ok=True)
        LOGGER.info(
            "录制文件完成: group=%s, path=%s, duration=%ss, size=%s bytes",
            group_name,
            final_path,
            detail["format"]["duration"],
            detail["format"]["size"],
        )
        if interrupted:
            LOGGER.info("收到 Ctrl+C，录制已收尾，通知上层退出: group=%s", group_name)
            raise KeyboardInterrupt
        return final_path

    def close(self) -> None:
        """确保没有遗留的 ffmpeg 进程（异常退出或会话关闭时调用）。"""
        process, self._active_process = self._active_process, None
        if process is not None:
            self._stop_process(process)

    # -- 内部实现 -----------------------------------------------------------

    def _build_command(
        self,
        window: x11.WindowInfo,
        display: str,
        audio_source: str,
        part_path: Path,
    ) -> list[str]:
        return build_record_command(
            self._ffmpeg,
            window.window_id,
            display,
            audio_source,
            part_path,
            self._video_codec,
        )

    def _verify_audio(self, final_path: Path, interrupted: bool) -> None:
        """音频整体静音按录制失败处理；读不到音量统计只记 WARNING 放行。"""
        mean_volume = probe_audio_mean_volume(self._ffmpeg, final_path)
        if mean_volume is None:
            LOGGER.warning("无法读取录制音频音量，跳过音频静音校验: %s", final_path)
            return
        if mean_volume > AUDIO_SILENCE_MEAN_VOLUME_DB:
            return
        error = RecordingAudioSilentError(
            f"录制音频静音: mean_volume={mean_volume:.1f} dB"
            f" <= {AUDIO_SILENCE_MEAN_VOLUME_DB:.0f} dB"
        )
        LOGGER.error("%s，保留 %s", error, final_path)
        if interrupted:
            LOGGER.error("收到 Ctrl+C 且录制音频静音，保留 %s 后退出", final_path)
            raise KeyboardInterrupt from error
        raise error

    def _resolve_audio_source(self) -> str:
        if self._audio_source != AUTO_AUDIO_SOURCE:
            return self._audio_source
        candidates = audio_source_candidates()
        for source in candidates:
            if probe_audio_source(self._ffmpeg, source):
                LOGGER.info("使用音频源: %s", source)
                return source
        tried = "、".join(candidates) or "无候选"
        raise AudioSourceError(f"没有可用的系统音频源，已尝试: {tried}")

    def _monitor(
        self,
        window: x11.WindowInfo,
        process: subprocess.Popen,
        stop: Callable[[], bool] | None,
        initial_geometry: tuple[int, int],
        detector: EndDetector | None,
    ) -> str:
        next_ocr_at = time.monotonic() + OCR_INTERVAL_SECONDS
        while True:
            exit_code = process.poll()
            if exit_code is not None:
                return f"FFmpeg 提前退出（退出码 {exit_code}）"
            if stop is not None and stop():
                return "配置停止条件命中"
            if not x11.window_exists(window.window_id):
                return "直播窗口已关闭"
            geometry = x11.window_geometry(window.window_id)
            if geometry is None:
                return "直播窗口已关闭"
            if tuple(geometry) != tuple(initial_geometry):
                raise WindowResizedError(window.window_id, initial_geometry, geometry)
            now = time.monotonic()
            if detector is not None and now >= next_ocr_at:
                next_ocr_at = now + OCR_INTERVAL_SECONDS
                if self._shows_end_marker(window, detector):
                    return "识别到直播已结束"
            time.sleep(POLL_INTERVAL_SECONDS)

    def _shows_end_marker(self, window: x11.WindowInfo, detector: EndDetector) -> bool:
        try:
            image = x11.capture(window)
        except Exception as error:  # 截图偶发失败不终止录制
            LOGGER.warning("直播窗口截图失败，跳过本次结束检测: %s", error)
            return False
        height, width = image.shape[:2]
        items = detector.recognize(image, (0, 0, width, height), [ui.END_TEXT])
        return ui.find_end_marker(items) is not None

    def _stop_process(self, process: subprocess.Popen) -> None:
        if process.poll() is not None:
            return
        try:
            process.send_signal(signal.SIGINT)
        except (OSError, ProcessLookupError):
            LOGGER.warning("发送 SIGINT 失败", exc_info=True)
        try:
            process.wait(timeout=FFMPEG_STOP_TIMEOUT_SECONDS)
            return
        except subprocess.TimeoutExpired:
            LOGGER.warning("FFmpeg 未在 %s 秒内退出，改为 terminate", FFMPEG_STOP_TIMEOUT_SECONDS)
        process.terminate()
        try:
            process.wait(timeout=FFMPEG_TERMINATE_TIMEOUT_SECONDS)
            return
        except subprocess.TimeoutExpired:
            LOGGER.warning("FFmpeg 未响应 terminate，改为 kill")
        process.kill()
        process.wait()


def _require_program(name: str) -> str:
    path = shutil.which(name)
    if path is None:
        raise FileNotFoundError(f"未找到 {name}，请先安装 FFmpeg 并加入 PATH")
    return path
