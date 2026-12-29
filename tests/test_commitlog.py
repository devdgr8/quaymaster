"""The log's promise: everything flushed survives, and what survives is exactly a prefix."""

from __future__ import annotations

import asyncio
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from quaymaster.commitlog import CommitLog, CorruptRecord, GroupCommit, LogFailed

batches = st.lists(st.lists(st.binary(max_size=60), max_size=5), min_size=1, max_size=12)


def contents(log: CommitLog, start: int = 0) -> list[bytes]:
    return [payload for _, payload in log.read(start)]


@settings(deadline=None, max_examples=60)
@given(batches, st.integers(40, 400), st.data())
def test_power_cut_at_any_byte_loses_only_what_was_never_flushed(
    writes: list[list[bytes]], segment_bytes: int, data: st.DataObject
) -> None:
    with tempfile.TemporaryDirectory() as folder:
        log = CommitLog(folder, segment_bytes=segment_bytes, index_every=50)
        flushed_upto = data.draw(st.integers(0, len(writes)), label="batches flushed")
        everything: list[bytes] = []
        durable, durable_file, durable_size = 0, None, 0
        for i, batch in enumerate(writes):
            log.append(batch)
            everything += batch
            if i < flushed_upto:
                log.sync()
                durable = len(everything)
                durable_file = log._segments[-1].path
                durable_size = log._segments[-1].size
        log._file.flush()
        log._file.close()

        # The crash: the last file is cut at a random byte past the last flush, and may be followed
        # by garbage, which is what a half-written disk block looks like.
        last = sorted(Path(folder).glob("*.seg"))[-1]
        raw = last.read_bytes()
        floor = durable_size if last == durable_file else 0
        cut = data.draw(st.integers(floor, len(raw)), label="cut at")
        last.write_bytes(raw[:cut] + data.draw(st.binary(max_size=30), label="garbage"))

        reopened = CommitLog(folder, segment_bytes=segment_bytes, index_every=50)
        survived = contents(reopened)
        assert survived == everything[: len(survived)]
        assert len(survived) >= durable
        assert reopened.next_offset == len(survived)

        reopened.append([b"life goes on"])
        assert contents(reopened) == [*survived, b"life goes on"]
        reopened.close()


@settings(deadline=None, max_examples=40)
@given(batches, st.integers(0, 70))
def test_reading_from_any_offset(writes: list[list[bytes]], start: int) -> None:
    with tempfile.TemporaryDirectory() as folder:
        log = CommitLog(folder, segment_bytes=150, index_every=40)
        everything = [p for batch in writes for p in batch]
        for batch in writes:
            log.append(batch)
        assert list(log.read(start)) == list(enumerate(everything))[start:]
        log.close()
        assert contents(CommitLog(folder)) == everything


def test_damage_in_the_settled_part_is_reported_not_skipped(tmp_path: Path) -> None:
    log = CommitLog(tmp_path, segment_bytes=100)
    log.append([b"x" * 50 for _ in range(6)])
    log.close()
    first = sorted(tmp_path.glob("*.seg"))[0]
    raw = bytearray(first.read_bytes())
    raw[30] ^= 0xFF
    first.write_bytes(raw)
    reader = CommitLog(tmp_path)
    reader._segments[0].loaded = True  # the damage happened after this segment was indexed
    with pytest.raises(CorruptRecord):
        contents(reader)


def test_retention_drops_whole_old_segments(tmp_path: Path) -> None:
    log = CommitLog(tmp_path, segment_bytes=1000, retain_bytes=5000)
    for i in range(300):
        log.append([b"%04d" % i * 20])
    assert log.bytes_on_disk <= 6200
    assert log.first_offset > 0
    first, payload = next(iter(log.read(0)))
    assert first == log.first_offset
    assert payload == b"%04d" % first * 20


def test_concurrent_writers_share_flushes(tmp_path: Path) -> None:
    async def run() -> tuple[int, int]:
        log = CommitLog(tmp_path)
        group = GroupCommit(log)
        offsets = await asyncio.gather(*(group.append([b"w%d" % i]) for i in range(200)))
        assert sorted(offsets) == list(range(200))
        log.close()
        return group.flushes, len(contents(CommitLog(tmp_path)))

    flushes, stored = asyncio.run(run())
    assert stored == 200
    assert flushes < 20


def test_a_flush_and_the_step_to_the_next_segment_at_the_same_time(tmp_path: Path) -> None:
    """The flush runs on another thread. It used to fail when the writer had just closed the file."""
    before = sys.getswitchinterval()
    sys.setswitchinterval(1e-5)  # let the threads get in each other's way as often as possible
    try:
        for run in range(8):
            log, stop, wrong = CommitLog(tmp_path / str(run), segment_bytes=150), threading.Event(), []

            def flush(log: CommitLog = log, stop: threading.Event = stop, wrong: list[Any] = wrong) -> None:
                while not stop.is_set() and not wrong:
                    try:
                        log.sync()
                    except Exception as error:
                        wrong.append(error)

            other = threading.Thread(target=flush)
            other.start()
            written = [f"{n:040d}".encode() for n in range(60)]
            for payload in written:
                log.append([payload])
            stop.set()
            other.join()
            assert not wrong
            assert not log.failed
            assert contents(log) == written
            log.close()
    finally:
        sys.setswitchinterval(before)


def test_a_failed_flush_is_reported_to_every_writer_and_never_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    def full_disk(fd: int) -> None:
        nonlocal calls
        calls += 1
        raise OSError("no space left on device")

    async def run() -> list[object]:
        log = CommitLog(tmp_path)
        monkeypatch.setattr("quaymaster.commitlog.flush_to_disk", full_disk)
        group = GroupCommit(log)
        results = await asyncio.gather(*(group.append([b"x"]) for _ in range(3)), return_exceptions=True)
        with pytest.raises(LogFailed):  # the disk "recovering" must not hide what was lost
            log.append([b"later"])
        with pytest.raises(OSError, match="no space"):
            log.sync()
        return list(results)

    assert all(isinstance(r, OSError) for r in asyncio.run(run()))
    assert calls == 1
