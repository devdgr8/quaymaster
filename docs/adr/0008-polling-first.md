# 8. Look at the cluster every few seconds instead of watching it

**Status:** accepted, and expected to change

## Context

Kubernetes controllers usually keep a local cache through *watches*. That is efficient, and it is a good deal
of code with well-known traps: expired resource versions, missed events, relisting, bookmarks.

## Decision

One full look per interval, with `resourceVersion=0`, so the API server answers from its memory and not from
etcd. Six small requests every 15 seconds.

## Consequences

* A look is a complete picture. There is no such thing as a missed event.
* An old picture is harmless, because no decision relies on it alone: every write is checked again by the
  server against the version that the decision was based on.
* A change is noticed up to one interval late.
* The price grows with the namespace: a few thousand pods are fine, tens of thousands are not.

## When to revisit

At a few thousand pods, or when several namespaces share one instance. `fetch()` and `install()` are already
separate: a watch cache would replace the first and leave the second as it is.
