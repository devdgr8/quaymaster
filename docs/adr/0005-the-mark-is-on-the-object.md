# 5. "Exactly once" by leaving a mark on the object itself

**Status:** accepted

## Context

A process can die between changing production and writing down that it did. After the restart nobody knows
which of the two happened. Trying again might roll back twice, and the second time to a release nobody
wanted. Not trying again might leave a half-finished rescue.

No amount of care on our own disk can close this gap, because the change and the note are in two systems.

## Decision

The action's id is written onto the Deployment, as an annotation, **by the same request that changes it**.
Kubernetes applies both or neither. Before every write the adapter looks for the id: if it is there, the
work is done, and the receipt stored next to it says how to undo it.

The same request carries the `resourceVersion` that was read a moment before, and the adapter compares a
fingerprint of the spec with the one the gate looked at. So a change made by anyone in between is never overwritten.
(The first version compared `metadata.generation`. That number also moves when an autoscaler sets the replicas, so on
a busy service, of all places, a wrong change could not have been undone.)

## Consequences

* Recovery needs no code of its own: a new process repeats the last step, and the step is safe to repeat.
  [`tests/test_crash.py`](../../tests/test_crash.py) kills the process at every write to disk and to
  production, and compares the outcome with an undisturbed run.
* Ids must never repeat. They are random, and not a counter, because a counter that starts again after a lost
  disk would make a new action look like one that has already happened.
* The mark must hold the version the object is *going to have*. A server-side dry run of the same patch
  tells it beforehand.

## Alternatives

* **A distributed transaction.** Kubernetes takes no part in one.
* **"At least once" and hope.** Fine for a restart, wrong for a rollback.
