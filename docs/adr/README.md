# Decisions

Why things are the way they are, what else was considered, and when to think again.

1. [The gate is ordinary code, and its answers can only get stricter](0001-the-gate-is-code.md)
2. [Telemetry goes through an embedded commit log, not through Kafka](0002-an-embedded-commit-log.md)
3. [State and audit log share one SQLite file](0003-one-file-for-state-and-audit.md)
4. [One event loop, and not a single lock](0004-one-event-loop-no-locks.md)
5. ["Exactly once" by leaving a mark on the object itself](0005-the-mark-is-on-the-object.md)
6. [One writer at a time, and a number that stops the previous one](0006-one-writer-and-a-fencing-epoch.md)
7. [A service needs evidence against itself before anything else counts](0007-evidence-multiplies.md)
8. [Look at the cluster every few seconds instead of watching it](0008-polling-first.md)
9. [Every measurement says how far it lives in the past](0009-numbers-live-in-the-past.md)
