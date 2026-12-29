# 3. State and audit log share one SQLite file

**Status:** accepted

## Context

"What did the agent do?" must have one answer. If the state sits in one store and the audit trail in
another, there is a moment between the two writes, and a crash will eventually find it.

## Decision

Actions, incidents and the audit log are tables in one SQLite database
([`store.py`](../../src/quaymaster/store.py)), in WAL mode with `synchronous=FULL`. A change of state and its
audit entry commit in the same transaction. The audit entries are the leaves of a Merkle tree with the
hashing rules of RFC 6962, the ones Certificate Transparency uses.

## Consequences

* There is no state without a record, and no record without the state.
* Anyone who noted yesterday's root can check, with a handful of hashes, that nothing before it was
  rewritten: `quaymaster audit state.db --size N --root HEX`, or in the browser.
* The conditional `UPDATE ... WHERE id = ? AND state = ?` means that two processes which both believe they
  own an action cannot both move it.
* The price: tamper-*evident* is not tamper-*proof*. Whoever owns the disk can delete the file. The log only
  guarantees that nobody can rewrite it unnoticed, provided someone else keeps a root now and then.

## Alternatives

* **PostgreSQL.** The right answer for a hosted, multi-tenant version, and the schema is ready for it. For
  one installation it is one more thing that can be down during an outage.
* **A plain hash chain.** Simpler, but checking one entry means replaying all of them.
