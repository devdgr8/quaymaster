"""A segmented, checksummed, append-only log on local disk.

Every telemetry batch is written here before it is acknowledged. That buys two things: after a crash
the detector rebuilds its baselines by replaying the last few minutes instead of starting blind, and
any past incident can be replayed through a new version of the engine.

It is deliberately the storage half of Kafka and nothing else. ADR-0002 explains why it is embedded.

On disk, a segment is a run of records: ``length | crc32 | offset | payload``. The checksum covers
the offset too, so a stale block left over from an earlier file cannot be mistaken for a record.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import struct
import sys
import zlib
from bisect import bisect_right
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path

_HEADER = struct.Struct("<IIQ")
_SUFFIX = ".seg"


class CorruptRecord(Exception):
    """A record in the settled part of the log failed its checksum: disk damage, not a torn write."""


class LogFailed(Exception):
    """A flush failed earlier, so nothing more is accepted until the log is reopened."""


def flush_to_disk(fd: int) -> None:
    """Make written bytes survive a power cut.

    On macOS, fsync() only hands data to the drive, which may keep it in a volatile cache.
    F_FULLFSYNC is the call that really waits.
    """
    if sys.platform == "darwin":
        import fcntl

        with contextlib.suppress(OSError):
            fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
            return
    os.fsync(fd)


def _checksum(offset: int, payload: bytes) -> int:
    return zlib.crc32(payload, zlib.crc32(offset.to_bytes(8, "little")))


@dataclass(slots=True)
class _Segment:
    path: Path
    base: int  # offset of its first record
    size: int = 0
    next_offset: int = 0
    # Sparse index: every few KB, "record <offset> starts at byte <position>".
    index_offsets: list[int] = field(default_factory=list)
    index_positions: list[int] = field(default_factory=list)
    loaded: bool = False


class CommitLog:
    def __init__(
        self,
        folder: str | Path,
        *,
        segment_bytes: int = 16 * 1024 * 1024,
        index_every: int = 4096,
        retain_bytes: int | None = None,
    ) -> None:
        self._folder = Path(folder)
        self._folder.mkdir(parents=True, exist_ok=True)
        self._segment_bytes = segment_bytes
        self._index_every = index_every
        self._retain_bytes = retain_bytes
        self.recovered_bytes_dropped = 0
        self._failure: OSError | None = None

        paths = sorted(self._folder.glob(f"*{_SUFFIX}"))
        self._segments = [_Segment(p, base=int(p.stem), next_offset=int(p.stem)) for p in paths]
        for older, newer in zip(self._segments, self._segments[1:], strict=False):
            older.size, older.next_offset = older.path.stat().st_size, newer.base
        if not self._segments:
            self._segments.append(self._create(0))
        self._recover(self._segments[-1])
        self._file = self._segments[-1].path.open("ab", buffering=1024 * 1024)

    # ------------------------------------------------------------------ opening

    def _create(self, base: int) -> _Segment:
        path = self._folder / f"{base:020d}{_SUFFIX}"
        path.touch()
        # A new file is only durable once the directory entry pointing at it is.
        fd = os.open(self._folder, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        return _Segment(path, base=base, next_offset=base, loaded=True)

    def _recover(self, segment: _Segment) -> None:
        """Keep every whole record of the last segment and cut off whatever a crash left behind.

        Only the last segment can hold a half-written record: a segment is flushed before the next
        one is created.
        """
        data = segment.path.read_bytes()
        good = self._scan(segment, data)
        if good < len(data):
            self.recovered_bytes_dropped = len(data) - good
            with segment.path.open("r+b") as handle:
                handle.truncate(good)
                flush_to_disk(handle.fileno())
        segment.size = good

    def _scan(self, segment: _Segment, data: bytes) -> int:
        """Index the valid prefix of ``data``; return its length in bytes."""
        segment.index_offsets, segment.index_positions = [], []
        position, offset, last_indexed = 0, segment.base, -self._index_every
        while position + _HEADER.size <= len(data):
            length, crc, stored = _HEADER.unpack_from(data, position)
            end = position + _HEADER.size + length
            if stored != offset or end > len(data):
                break
            if _checksum(offset, data[position + _HEADER.size : end]) != crc:
                break
            if position - last_indexed >= self._index_every:
                segment.index_offsets.append(offset)
                segment.index_positions.append(position)
                last_indexed = position
            position, offset = end, offset + 1
        segment.next_offset, segment.loaded = offset, True
        return position

    # ------------------------------------------------------------------ writing

    @property
    def failed(self) -> bool:
        return self._failure is not None

    @property
    def next_offset(self) -> int:
        return self._segments[-1].next_offset

    @property
    def first_offset(self) -> int:
        return self._segments[0].base

    @property
    def bytes_on_disk(self) -> int:
        return sum(s.size for s in self._segments)

    def append(self, payloads: Sequence[bytes]) -> int:
        """Buffer records and return the first one's offset. Not durable until :meth:`sync`."""
        if self._failure:
            raise LogFailed(str(self._failure))
        first = self.next_offset
        for payload in payloads:
            segment = self._segments[-1]
            if segment.size >= self._segment_bytes:
                segment = self._roll()
            offset = segment.next_offset
            due = not segment.index_positions
            if due or segment.size - segment.index_positions[-1] >= self._index_every:
                segment.index_offsets.append(offset)
                segment.index_positions.append(segment.size)
            self._file.write(_HEADER.pack(len(payload), _checksum(offset, payload), offset))
            self._file.write(payload)
            segment.size += _HEADER.size + len(payload)
            segment.next_offset += 1
        return first

    def _roll(self) -> _Segment:
        self.sync()
        self._file.close()
        self._segments.append(self._create(self.next_offset))
        self._file = self._segments[-1].path.open("ab", buffering=1024 * 1024)
        if self._retain_bytes is not None:
            while len(self._segments) > 1 and self.bytes_on_disk > self._retain_bytes:
                self._segments.pop(0).path.unlink()
        return self._segments[-1]

    def sync(self) -> None:
        """Flush to disk. A failure is final, never retried.

        After a failed fsync, Linux may mark the unwritten pages clean, so a second fsync reports
        success for data that is gone. PostgreSQL learned this the hard way in 2018. Reopening the
        log re-reads what is really on disk, which is the only safe way on.

        This may run on another thread while the writer moves on to the next segment and closes this
        file. That is fine: the writer has flushed it first, with everything we were asked to flush.
        """
        if self._failure:
            raise self._failure
        file = self._file
        try:
            file.flush()
            flush_to_disk(file.fileno())
        except (OSError, ValueError) as error:
            if not file.closed:
                self._failure = error if isinstance(error, OSError) else OSError(str(error))
        if self._failure:  # ours, or the writer's in the meantime: then ours may have been told a lie
            raise self._failure

    def close(self) -> None:
        if not self._file.closed:
            if not self._failure:
                self.sync()
            self._file.close()

    # ------------------------------------------------------------------ reading

    def read(self, start: int) -> Iterator[tuple[int, bytes]]:
        """Records from offset ``start`` on (or the oldest kept, if ``start`` was deleted).

        Two binary searches, segment then sparse index, land within a few KB of the record.
        """
        self._file.flush()
        start = max(start, self.first_offset)
        which = max(0, bisect_right([s.base for s in self._segments], start) - 1)
        for segment in self._segments[which:]:
            if not segment.loaded:
                self._scan(segment, segment.path.read_bytes())
            entry = bisect_right(segment.index_offsets, start) - 1
            position = segment.index_positions[entry] if entry >= 0 else 0
            end_of_segment = segment.size
            with segment.path.open("rb") as handle:
                handle.seek(position)
                while position < end_of_segment:
                    length, crc, offset = _HEADER.unpack(handle.read(_HEADER.size))
                    payload = handle.read(length)
                    if _checksum(offset, payload) != crc:
                        raise CorruptRecord(f"{segment.path.name} at byte {position}")
                    position += _HEADER.size + length
                    if offset >= start:
                        yield offset, payload


class GroupCommit:
    """Many writers, one flush.

    A flush costs milliseconds however little it writes. Writers that arrive while one is running
    wait for the next, which covers all of them. Throughput then grows with load instead of being
    capped at one batch per flush, and nobody is told "saved" before it is.
    """

    def __init__(self, log: CommitLog) -> None:
        self._log = log
        self._waiting: list[asyncio.Future[None]] = []
        self._task: asyncio.Task[None] | None = None
        self.flushes = 0

    async def append(self, payloads: Sequence[bytes]) -> int:
        offset = self._log.append(payloads)
        done: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._waiting.append(done)
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._drain())
        await done
        return offset

    async def _drain(self) -> None:
        while self._waiting:
            batch, self._waiting = self._waiting, []
            try:
                await asyncio.to_thread(self._log.sync)
            except Exception as error:  # whatever it is, nobody may be left waiting
                for waiter in batch:
                    if not waiter.done():
                        waiter.set_exception(error)
                continue
            self.flushes += 1
            for waiter in batch:
                if not waiter.done():
                    waiter.set_result(None)
