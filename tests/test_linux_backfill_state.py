"""BackfillState 单元测试：原子写、恢复规则与残留清理。"""

from __future__ import annotations

import json
import threading
from pathlib import Path

from dingtalk_live_recorder.linux.state import (
    STATE_FILENAME,
    BackfillState,
    entry_key,
)

PROBE = lambda path: path.is_file()  # noqa: E731


def make_state(tmp_path: Path) -> BackfillState:
    return BackfillState(tmp_path, probe=PROBE)


def test_save_and_reload_keep_entries_identical(tmp_path: Path) -> None:
    state = make_state(tmp_path)
    first = entry_key("群A", "第一集.mp4")
    second = entry_key("群A", "第二集.mp4")
    state.mark(first, "pending")
    state.mark(second, "failed", error="ffmpeg 失败")

    reloaded = make_state(tmp_path)

    assert reloaded.entries() == state.entries()
    assert reloaded.status(first) == "pending"
    assert reloaded.status(second) == "failed"
    assert reloaded.entry(second)["error"] == "ffmpeg 失败"
    # 原子写只留状态文件，不残留临时文件。
    assert sorted(path.name for path in tmp_path.iterdir()) == [STATE_FILENAME]
    json.loads((tmp_path / STATE_FILENAME).read_text(encoding="utf-8"))


def test_concurrent_writes_never_produce_partial_json(tmp_path: Path) -> None:
    make_state(tmp_path).mark(entry_key("群A", "seed.mp4"), "pending")
    targets = [tmp_path / STATE_FILENAME]
    errors: list[Exception] = []

    def writer(index: int) -> None:
        state = make_state(tmp_path)
        try:
            for round_index in range(30):
                state.mark(
                    entry_key(f"群{index}", f"{round_index}.mp4"),
                    "pending",
                )
        except Exception as error:  # pragma: no cover - 失败时用于定位
            errors.append(error)

    threads = [threading.Thread(target=writer, args=(index,)) for index in range(4)]
    for thread in threads:
        thread.start()
    for _ in range(200):
        text = targets[0].read_text(encoding="utf-8")
        json.loads(text)
    for thread in threads:
        thread.join()

    assert not errors
    json.loads(targets[0].read_text(encoding="utf-8"))
    assert not [path for path in tmp_path.iterdir() if path.suffix == ".tmp"]


def test_recovery_resets_recording_and_missing_done_and_cleans_partials(
    tmp_path: Path,
) -> None:
    state = make_state(tmp_path)
    recording_key = entry_key("群A", "会中断.mp4")
    missing_key = entry_key("群A", "被删除.mp4")
    done_key = entry_key("群A", "已完成.mp4")
    failed_key = entry_key("群A", "失败过.mp4")
    done_output = tmp_path / "已完成_20260101_000000.mkv"
    done_output.write_bytes(b"video")

    state.mark(recording_key, "recording")
    state.mark(missing_key, "done", output=tmp_path / "不存在.mkv")
    state.mark(done_key, "done", output=done_output)
    state.mark(failed_key, "failed", error="中断")

    recording_part = tmp_path / f"{state.part_prefix(recording_key)}20260101_000000.part.mkv"
    failed_part = tmp_path / f"{state.part_prefix(failed_key)}20260101_000000.part.mkv"
    unrelated = tmp_path / "其他任务.part.mkv"
    for path in (recording_part, failed_part, unrelated):
        path.write_bytes(b"partial")

    recovered = make_state(tmp_path)

    assert recovered.status(recording_key) == "pending"
    assert recovered.status(missing_key) == "pending"
    assert recovered.status(done_key) == "done"
    assert recovered.status(failed_key) == "failed"
    assert not recording_part.exists()
    assert not failed_part.exists()
    assert unrelated.exists()
    assert recovered.is_done(done_key)


def test_is_done_requires_readable_output(tmp_path: Path) -> None:
    state = make_state(tmp_path)
    key = entry_key("群A", "回放.mp4")
    output = tmp_path / "回放.mkv"
    output.write_bytes(b"video")
    state.mark(key, "done", output=output)

    assert state.is_done(key)

    broken = BackfillState(tmp_path, probe=lambda path: False)
    assert not broken.is_done(key)
    assert broken.status(key) == "pending"
