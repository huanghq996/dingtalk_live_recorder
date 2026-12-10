"""BackfillState 单元测试：原子写、恢复规则与残留清理。"""

from __future__ import annotations

import json
import logging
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

    recording_part = tmp_path / "会中断_20260101_000000.part.mkv"
    failed_part = tmp_path / "失败过_20260101_000000.part.mkv"
    unrelated = tmp_path / "其他任务.part.mkv"

    state.mark(recording_key, "recording", part=recording_part)
    state.mark(missing_key, "done", output=tmp_path / "不存在.mkv")
    state.mark(done_key, "done", output=done_output)
    state.mark(failed_key, "failed", error="中断", part=failed_part)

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
    ("case", "recorded", "other_files", "clean_file", "removed_count", "kept", "warns"),
    [
        (
            "安全文件名碰撞",
            (
                ("A?.mp4", "群_回放_A__20261210_120000.part.mkv"),
                ("A*.mp4", "群_回放_A__20261210_120001.part.mkv"),
            ),
            (),
            "A?.mp4",
            2,
            (
                "群_回放_A__20261210_120001.part.mkv",
                "群_回放_A__20261210_120001.part.mkv.ffmpeg.log",
            ),
            False,
        ),
        (
            "前缀更长的其他条目",
            (("A.mp4", "群_回放_A_20261210_120000.part.mkv"),),
            ("群_回放_A_B_20261210_120000.part.mkv",),
            "A.mp4",
            2,
            ("群_回放_A_B_20261210_120000.part.mkv",),
            False,
        ),
        (
            "glob 字符不扩展",
            (("A[1].mp4", "群_回放_A[1]_20261210_120000.part.mkv"),),
            ("群_回放_A1_20261210_120000.part.mkv",),
            "A[1].mp4",
            2,
            ("群_回放_A1_20261210_120000.part.mkv",),
            False,
        ),
        (
            "无记录不删",
            (("B.mp4", None),),
            ("群_回放_B_20261210_120000.part.mkv",),
            "B.mp4",
            0,
            ("群_回放_B_20261210_120000.part.mkv",),
            True,
        ),
    ],
)
def test_clean_partials_uses_recorded_paths(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    case: str,
    recorded: tuple[tuple[str, str | None], ...],
    other_files: tuple[str, ...],
    clean_file: str,
    removed_count: int,
    kept: tuple[str, ...],
    warns: bool,
) -> None:
    state = make_state(tmp_path)
    for file_name, part_name in recorded:
        key = state.key("群", file_name)
        if part_name is None:
            state.mark(key, "pending")
            continue
        part = tmp_path / part_name
        part.write_bytes(b"partial")
        (tmp_path / f"{part_name}.ffmpeg.log").write_bytes(b"log")
        state.mark(key, "pending", part=part)
    for name in other_files:
        (tmp_path / name).write_bytes(b"partial")

    with caplog.at_level(logging.WARNING):
        removed = state.clean_partials(state.key("群", clean_file))

    assert removed == removed_count, case
    cleaned_part = next(
        (part for file_name, part in recorded if file_name == clean_file), None
    )
    if cleaned_part is not None:
        assert not (tmp_path / cleaned_part).exists(), case
        assert not (tmp_path / f"{cleaned_part}.ffmpeg.log").exists(), case
    for name in kept:
        assert (tmp_path / name).exists(), case
    if warns:
        assert any("无法归属" in record.getMessage() for record in caplog.records), case


def test_legacy_state_without_part_keeps_unowned_leftovers(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    key = entry_key("群", "A.mp4")
    (tmp_path / STATE_FILENAME).write_text(
        json.dumps(
            {
                "version": 1,
                "entries": {
                    key: {
                        "status": "recording",
                        "output": "",
                        "attempts": 1,
                        "updated_at": "",
                        "error": "",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    leftover = tmp_path / "群_回放_A_20261210_120000.part.mkv"
    leftover.write_bytes(b"partial")

    with caplog.at_level(logging.WARNING):
        state = make_state(tmp_path)

    assert state.status(key) == "pending"
    assert leftover.exists()
    assert any("无法归属" in record.getMessage() for record in caplog.records)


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
