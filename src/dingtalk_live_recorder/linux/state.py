"""回放补录状态：去重、断点恢复与原子写入。

状态文件 ``<output_dir>/.linux-backfill-state.json``，键为 ``群名|文件名``。
写入用同目录临时文件 + :func:`os.replace`，读者永远看不到半截 JSON；加载时按
恢复规则把 ``recording`` 与失效的 ``done`` 回退成 ``pending``，并清理对应条目的
``*.part.mkv`` 残留。
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path

LOGGER = logging.getLogger(__name__)

STATE_VERSION = 1
STATE_FILENAME = ".linux-backfill-state.json"
STATUS_PENDING = "pending"
STATUS_RECORDING = "recording"
STATUS_DONE = "done"
STATUS_FAILED = "failed"
STATUSES = frozenset({STATUS_PENDING, STATUS_RECORDING, STATUS_DONE, STATUS_FAILED})
PROBE_TIMEOUT_SECONDS = 30
PART_SUFFIX_PATTERN = re.compile(r"^\d{8}_\d{6}\.part\.mkv(?:\.ffmpeg\.log)?$")


def entry_key(group: str, file_name: str) -> str:
    """去重键：同一回放在不同群视为不同条目。"""
    return f"{group}|{file_name}"


def _split_key(key: str) -> tuple[str, str]:
    group, _, file_name = key.rpartition("|")
    return group, file_name


def _default_probe(path: Path) -> bool:
    """文件存在且 ffprobe 能读出 format 段。"""
    if not path.is_file():
        return False
    ffprobe = shutil.which("ffprobe")
    if ffprobe is None:
        LOGGER.warning("未找到 ffprobe，无法校验录制文件，不视为已完成: %s", path)
        return False
    try:
        result = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if result.returncode != 0:
        return False
    try:
        detail = json.loads(result.stdout)
    except json.JSONDecodeError:
        return False
    return bool(detail.get("format"))


class BackfillState:
    """`<output_dir>/.linux-backfill-state.json` 的读写与恢复。"""

    def __init__(
        self,
        output_dir: Path,
        *,
        probe: Callable[[Path], bool] | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._output_dir = Path(output_dir)
        self._path = self._output_dir / STATE_FILENAME
        self._probe = probe or _default_probe
        self._now = now or datetime.now
        self._lock = threading.RLock()
        self._entries: dict[str, dict] = {}
        self._load()
        if self._recover():
            self.save()

    # -- 路径与条目 ---------------------------------------------------------

    @property
    def path(self) -> Path:
        return self._path

    @staticmethod
    def key(group: str, file_name: str) -> str:
        return entry_key(group, file_name)

    def status(self, key: str) -> str | None:
        with self._lock:
            entry = self._entries.get(key)
            return entry.get("status") if entry else None

    def entry(self, key: str) -> dict | None:
        with self._lock:
            entry = self._entries.get(key)
            return dict(entry) if entry else None

    def entries(self) -> dict[str, dict]:
        with self._lock:
            return {key: dict(entry) for key, entry in self._entries.items()}

    def is_done(self, key: str, path: Path | None = None) -> bool:
        """状态为 done 且输出文件存在、ffprobe 可读。"""
        with self._lock:
            entry = self._entries.get(key)
            if entry is None or entry.get("status") != STATUS_DONE:
                return False
            target = Path(path) if path is not None else entry.get("output")
        if not target:
            return False
        return bool(self._probe(Path(target)))

    def mark(
        self,
        key: str,
        status: str,
        output: str | Path | None = None,
        error: str = "",
    ) -> None:
        """更新条目并立即落盘；``recording`` 时累加 attempts。"""
        if status not in STATUSES:
            raise ValueError(f"未知状态: {status}")
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                entry = {
                    "status": STATUS_PENDING,
                    "output": "",
                    "attempts": 0,
                    "updated_at": "",
                    "error": "",
                }
                self._entries[key] = entry
            if status == STATUS_RECORDING:
                entry["attempts"] = int(entry.get("attempts", 0)) + 1
            entry["status"] = status
            if output is not None:
                entry["output"] = str(output)
            entry["error"] = str(error)
            entry["updated_at"] = self._now().isoformat(timespec="seconds")
            self.save()

    # -- 持久化 -------------------------------------------------------------

    def save(self) -> None:
        """临时文件 + ``os.replace`` 原子写；失败不留下临时文件。"""
        with self._lock:
            self._output_dir.mkdir(parents=True, exist_ok=True)
            payload = {"version": STATE_VERSION, "entries": self._entries}
            handle, temporary = tempfile.mkstemp(
                dir=self._output_dir,
                prefix=f"{STATE_FILENAME}.",
                suffix=".tmp",
            )
            try:
                with os.fdopen(handle, "w", encoding="utf-8") as stream:
                    json.dump(payload, stream, ensure_ascii=False, indent=2)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, self._path)
            except BaseException:
                try:
                    os.unlink(temporary)
                except FileNotFoundError:
                    pass
                raise

    def _load(self) -> None:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError) as error:
            LOGGER.warning("读取回放补录状态失败，按空状态继续: %s: %s", self._path, error)
            return
        if not isinstance(raw, Mapping):
            LOGGER.warning("回放补录状态格式异常，按空状态继续: %s", self._path)
            return
        version = raw.get("version", STATE_VERSION)
        if version != STATE_VERSION:
            LOGGER.warning("回放补录状态版本未知(%s)，按当前版本读取", version)
        entries = raw.get("entries")
        if not isinstance(entries, Mapping):
            LOGGER.warning("回放补录状态缺少 entries，按空状态继续: %s", self._path)
            return
        for key, value in entries.items():
            if not isinstance(value, Mapping):
                continue
            self._entries[str(key)] = {
                "status": str(value.get("status", STATUS_PENDING)),
                "output": str(value.get("output", "") or ""),
                "attempts": int(value.get("attempts", 0) or 0),
                "updated_at": str(value.get("updated_at", "") or ""),
                "error": str(value.get("error", "") or ""),
            }

    # -- 恢复 ---------------------------------------------------------------

    def _recover(self) -> bool:
        changed = False
        for key, entry in self._entries.items():
            status = entry.get("status")
            if status == STATUS_RECORDING:
                entry["status"] = STATUS_PENDING
                changed = True
            elif status == STATUS_DONE and not self.is_done(key):
                entry["status"] = STATUS_PENDING
                changed = True
            if entry.get("status") != STATUS_DONE:
                if self.clean_partials(key):
                    changed = True
        return changed

    def part_prefix(self, key: str) -> str:
        from .recorder import safe_filename

        group, file_name = _split_key(key)
        stem = Path(file_name).stem
        return f"{safe_filename(group)}_回放_{safe_filename(stem)}_"

    def clean_partials(self, key: str) -> int:
        """删除该条目遗留的 ``*.part.mkv`` 与对应 ffmpeg 日志。

        只匹配 ``<前缀><YYYYmmdd_HHMMSS>.part.mkv[.ffmpeg.log]``：前缀更长的
        其他条目以及含 glob 特殊字符的文件名不会被误删。
        """
        prefix = self.part_prefix(key)
        try:
            candidates = list(self._output_dir.iterdir())
        except FileNotFoundError:
            return 0
        removed = 0
        for leftover in candidates:
            name = leftover.name
            if not name.startswith(prefix):
                continue
            if PART_SUFFIX_PATTERN.match(name[len(prefix):]) is None:
                continue
            try:
                leftover.unlink()
            except FileNotFoundError:
                continue
            removed += 1
        if removed:
            LOGGER.info("清理未完成录制残留: key=%s, 文件数=%d", key, removed)
        return removed
