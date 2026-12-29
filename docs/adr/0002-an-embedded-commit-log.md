# 2. Telemetry goes through an embedded commit log, not through Kafka

**Status:** accepted

## Context

What is normal, and how much of the error budget is spent, is learned from the last hour of telemetry. If
that lives only in memory, every restart means starting blind, and restarts happen in the middle of
incidents. So batches have to be durable before they are acknowledged, and replayable.

## Decision

[`commitlog.py`](../../src/quaymaster/commitlog.py) is the storage half of Kafka in under 300 lines:
segments, checksums, a sparse index, recovery after a torn write, and group commit. Nothing else.

## Consequences

* Installing Quaymaster means installing one process. The tool that rescues production must not depend on
  the largest piece of production.
* A flush costs milliseconds however little it writes. Group commit lets everyone who arrives during one
  flush share the next, so throughput grows with load instead of being capped at one batch per flush.
* After a restart, a binary search over the log finds the last hour without reading the days before it.
* A failed flush is final. After a failed `fsync`, Linux may mark the unwritten pages as clean, and trying
  again then reports success for data that is gone. The log refuses all further writes until it is reopened
  and re-read. (PostgreSQL learned this in 2018.)
* The price: one disk. If the volume is lost, so are the baselines, and for a few minutes only failures and
  big changes count.

## When to revisit

When one installation has to serve many clusters, or a second consumer wants the same stream. Then the
log becomes a topic partitioned by cluster. The reader only needs `read(offset)`, so little else changes.
