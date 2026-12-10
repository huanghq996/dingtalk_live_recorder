"""BackfillState 单元测试：原子写、恢复规则与残留清理。"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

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


@pytest.mark.parametrize(
    ("case", "entry_file", "own_names", "foreign_names"),
    [
        (
            "前缀更长的其他条目",
            "A.mp4",
            (
                "群_回放_A_20261210_120000.part.mkv",
                "群_回放_A_20261210_120000.part.mkv.ffmpeg.log",
            ),
            ("群_回放_A_B_20261210_120000.part.mkv",),
        ),
        (
            "glob 字符不扩展",
            "A[1].mp4",
            ("群_回放_A[1]_20261210_120000.part.mkv",),
            ("群_回放_A1_20261210_120000.part.mkv",),
        ),
        (
            "缺时间戳的残片保留",
            "B.mp4",
            (),
            (
                "群_回放_B_.part.mkv",
                "群_回放_B_额外_20261210_120000.part.mkv",
            ),
        ),
    ],
)
def test_clean_partials_only_removes_exact_entry_leftovers(
    tmp_path: Path,
    case: str,
    entry_file: str,
    own_names: tuple[str, ...],
    foreign_names: tuple[str, ...],
) -> None:
    state = make_state(tmp_path)
    key = state.key("群", entry_file)
    for name in own_names + foreign_names:
        (tmp_path / name).write_bytes(b"partial")

    removed = state.clean_partials(key)

    assert removed == len(own_names), case
    for name in own_names:
        assert not (tmp_path / name).exists(), case
    for name in foreign_names:
        assert (tmp_path / name).exists(), case


@pytest.mark.parametrize(
    ("case", "content"),
    [
        ("非视频内容", b"not video"),
        ("非 MKV 内容", b"fake mkv"),
    ],
)
def test_is_done_without_ffprobe_never_trusts_file_size(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    content: bytes,
) -> None:
    from dingtalk_live_recorder.linux import state as state_module

    output = tmp_path / "bad.mkv"
    output.write_bytes(content)
    state = BackfillState(tmp_path)
    key = state.key("群", "a.mp4")
    state.mark(key, "done", output=output)
    monkeypatch.setattr(state_module.shutil, "which", lambda name: None)

    assert not state.is_done(key), case

    reloaded = BackfillState(tmp_path)
    assert reloaded.status(key) == "pending", case
