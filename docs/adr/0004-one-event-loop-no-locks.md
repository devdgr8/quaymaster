# 4. One event loop, and not a single lock

**Status:** accepted

## Context

Telemetry comes in, agents think, people click "approve", rollouts finish. All of it reads and changes the
same picture of production. The classic way is threads and locks. The classic result is a race that shows
up in the one incident that matters.

## Decision

Everything that decides runs on one asyncio loop, and a decision never waits for anything in the middle.
Agents wait for models *between* decisions. Time comes from the telemetry, not from the clock.

Slow reads (Prometheus, listing the namespace) run in threads and hand over a finished, immutable picture.

## Consequences

* No locks, no deadlocks, no torn reads. The gate and the action it clears see the same world.
* The same telemetry always gives the same decisions, so an incident can be replayed in a test
  (`test_the_same_telemetry_gives_the_same_decisions_in_every_process`).
* The price: one core. Measured, a round over 1,000 services fits into an interval many times over; see
  [BENCHMARKS](../BENCHMARKS.md). Beyond that, one process per cluster is the unit of scale, not one thread
  per service.
* A write to the Kubernetes API happens on the loop and can hold it up for as long as the API server takes
  to answer, five seconds at most per request. That is deliberate: nothing else should be decided while
  production is being changed.
