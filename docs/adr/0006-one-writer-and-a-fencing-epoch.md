# 6. One writer at a time, and a number that stops the previous one

**Status:** accepted

## Context

Two Quaymasters that both act on one cluster would undo each other's work. A lock is not enough: a process
can be paused (a slow disk, a suspended machine) while it holds the lock, wake up after someone else has
taken over, and finish the write it had begun.

## Decision

A Kubernetes `Lease` elects one leader. Each new leader gets the next **epoch**, and every write carries it.
The epoch is stored with the mark on the object. A write with a lower epoch than the one found there is
refused, whatever its sender believes about itself.

The chart runs **one** replica. During a failover nothing acts for up to 30 seconds. A clean shutdown hands
the lease over at once.

## Consequences

* A second instance is safe, just not useful yet: it watches and waits. The drill `second-instance` kills
  the leader on a real cluster and checks that there are never two.
* If the lease is deleted, the count continues above the highest epoch found on the cluster. Otherwise the
  old marks would lock out every new leader.
* It fails closed. No lease, no leader, no action.
* The price: for up to 30 seconds nobody helps. An outage in the same half minute as our own crash is rare,
  and two rescuers at once are worse than none.
