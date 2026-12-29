# Data structures and algorithms

Every structure here runs on a live code path. For each one: the question it answers in production, the
obvious way to answer it, why that is not good enough, and what it costs. The measurements come from
[`bench/speed.py`](../bench/speed.py).

| Question | Structure or algorithm | Cost |
|---|---|---|
| [What did this metric do lately?](#1-ring-buffer) | Ring buffer + binary search | O(1) to add, O(log n) to find a window |
| [What is normal?](#2-sliding-quantiles) | Sorted window | O(log n) to search, O(1) for any quantile |
| [What is the p99 of all pods together?](#3-ddsketch) | DDSketch | O(1) to add, merge by adding counts |
| [Who is to blame?](#4-random-walk-with-restart) | Random walk with restart (personalised PageRank) | O(E) per round, about 90 rounds at most |
| [How many users would this touch?](#5-blast-radius-tarjan-and-dynamic-programming) | Tarjan's components + dynamic programming | O(V + E) |
| [How did it reach the users?](#6-strongest-path) | Dijkstra on -log(strength) | O(E log V) |
| [Are these 40 alerts one incident?](#7-union-find) | Union-find | O(α(n)), practically constant |
| [Was the audit log rewritten?](#8-merkle-tree) | Merkle tree (RFC 6962) | O(log n) hashes per proof |
| [How do we survive a power cut?](#9-commit-log) | Append-only log, sparse index, group commit | O(1) to add, two binary searches to read |
| [Where in the log does the last hour begin?](#10-binary-search-over-a-file) | Binary search over records on disk | about 20 reads |
| [What are these million log lines saying?](#11-log-templates) | Fixed-depth parse tree + LRU | O(tokens) per line |
| [Have we seen this before?](#12-inverted-index-and-bm25) | Inverted index, BM25, top-k heap | Only the postings of the query's words |
| [Is this sender too fast?](#13-token-bucket) | Token bucket | O(1), two numbers per sender |

---

## 1. Ring buffer

[`ds/ring.py`](../src/quaymaster/ds/ring.py) · used by every metric and every error budget

**The question.** The last 720 samples of thousands of metrics, for ever, without the memory growing.

**The obvious way** is a list of `(time, value)` tuples, cut off at the front. A tuple of two floats costs about
100 bytes in Python, and cutting a list at the front moves everything behind it.

**Instead:** two flat arrays of doubles and one position that wraps around. 16 bytes per sample, nothing is ever
allocated after the start. Samples arrive in order of time, so "since 10:42" is a binary search, over a *logical*
order: position `i` really lives at `(head + i) % capacity`.

**Watch out for** the empty buffer, the exactly full one, and a sample older than the newest. That one is dropped:
sorting it in would cost O(n) and break everyone who assumes order.

## 2. Sliding quantiles

[`ds/sliding.py`](../src/quaymaster/ds/sliding.py) · defines "normal" for every metric

**The question.** Median and spread (the quartiles) of a moving window, on every tick, for every metric.

**The textbook answer** is two heaps with lazy deletion. It gives *one* quantile. We need three, so that would be
six heaps per metric.

**Instead:** the window kept as a sorted list, plus a queue that remembers which value leaves next. Finding a place
is a binary search. Inserting moves memory, which is O(n) on paper and one `memmove` of at most a few hundred bytes in practice.
Then every quantile is a lookup.

<!-- measured: sliding -->
**Measured:** 0.9 µs with 240 values. Sorting it every time takes 11 µs.
<!-- /measured -->

**The lesson** is worth more than the structure: for small n, memory that lies next to each other beats a better
exponent. Measure before you build the clever thing.

## 3. DDSketch

[`ds/ddsketch.py`](../src/quaymaster/ds/ddsketch.py) · Quaymaster's own latencies on `/metrics` · Masson et al., VLDB 2019

**The question.** p50 and p99 of millions of values without keeping them.

**The obvious way,** averaging the p99 of each pod, is wrong. Percentiles do not average: one slow pod out of ten
disappears in the mean.

**Instead:** count values in buckets whose borders grow by a constant *factor*. Each value `v` goes to bucket
`ceil(log(v) / log(γ))` with `γ = (1 + a) / (1 - a)`. Everything in a bucket is within `a` of its middle, so every
quantile is too. Two sketches are merged by adding their counts, and the result is as exact as one sketch that has
seen everything.

<!-- measured: ddsketch -->
**Measured:** 1,000,000 latencies, split over four pods and merged again, fit into 434 buckets. The worst error from p50 to p99.9 is 0.97%.
<!-- /measured -->

**Compared with:** t-digest has no guarantee, HdrHistogram needs a range fixed in advance, a sorted array needs
all the values.

## 4. Random walk with restart

[`ds/graph.py: blame_walk`](../src/quaymaster/ds/graph.py) · finding the cause

**The question.** `web`, `checkout` and `payments` all fail. Which one is *sick*, and which only suffer?

**The obvious way,** picking the service with the worst numbers, blames the front door: everything ends there.

**Instead:** imagine somebody who starts where users hurt. At each service they either follow a call, more likely
towards a callee that looks unhealthy, or stay, more likely if the service has trouble its callees do *not*
explain. With a chance of 15% they start over. Where they spend their time is the answer. This is PageRank with a
personal starting point and telemetry as the edge weights.

```mermaid
flowchart LR
  U(["users hurt"]) --> web --> checkout --> payments
  web --> search
  payments -->|"stays: its trouble<br/>is its own"| payments
```

It is computed by repeating "everyone passes their share on" until nothing moves. The restart makes it converge:
each round leaves at most 85% of the previous error, so 10⁻⁶ is reached after about 90 rounds, whatever the graph
looks like, loops included.

**Does it help?** Yes, and that was measured by leaving it out ([BENCHMARKS](BENCHMARKS.md#2-does-it-find-the-cause)):

<!-- measured: walk -->
In 1,140 simulated incidents the ranking *with* the walk was right 37 times when the one without it was wrong. The reverse happened never.
<!-- /measured -->

## 5. Blast radius: Tarjan and dynamic programming

[`ds/graph.py: components, exposure`](../src/quaymaster/ds/graph.py) · the gate's most important number

**The question.** If `payments` is disturbed, what share of user requests notices?

**The obvious way,** counting the services above it, answers a different question. A service that is called on
3 of 100 requests is not as important as one that is called on every request.

**Instead,** a recurrence. A request handled by `s` touches the target at most as often as its calls do:

    touch(target) = 1
    touch(s)      = min(1, Σ over calls s→c of (calls per request × touch(c)))

`touch(c)` has to be known before `touch(s)`: callees first. That is a topological order, which exists only without
cycles, and real call graphs have cycles. So Tarjan's algorithm first folds each cycle into one group. It has a
second property that is easy to overlook: it finishes a group only after every group it can reach. That *is* the
order we need, so no separate sort is necessary. Inside a cycle, the values start low and are raised until they agree
(a fixed point). If they never do, the worst is assumed.

**Why a sum, and not `1 - Π(1 - p)`?** The first version used the product, and it can be too *low*. It assumes that
calls are independent. Suppose half of the requests pay by card and the other half by UPI, and both end at the same
bank. The product says 75%, the truth is 100%. The sum is Boole's inequality: it holds however the calls depend on each
other. For a safety check, an answer that may be too high is fine and one that may be too low is a bug.

**Watch out for** recursion. A chain of 2,000 services would hit Python's limit, so Tarjan is written with an
explicit stack. [`test_ds.py`](../tests/test_ds.py) makes up kinds of requests with arbitrary habits, lets the graph see
only their averages, and checks that the bound is never below the truth.

## 6. Strongest path

[`ds/graph.py: strongest_path`](../src/quaymaster/ds/graph.py) · "how did it spread?", shown to people

**The question.** Of all the chains from `web` to `payments`, along which one is the trouble visible?

**The trick.** We want the path with the largest *product* of strengths between 0 and 1. The logarithm turns a product
into a sum, and the minus sign turns "largest" into "smallest": `-log(strength)` is never negative, so Dijkstra
applies. The same trick finds the most reliable route in a network, or the best chain of exchange rates (there with
Bellman-Ford, because rates can be above 1).

## 7. Union-find

[`ds/unionfind.py`](../src/quaymaster/ds/unionfind.py) · one incident instead of forty alerts

**The question.** Eleven services look sick. One fault or two?

**Instead of** a graph search for every new alert: every sick service starts as its own group, and each call
between two sick services merges two groups. With *union by size* and *path halving*, a step costs practically
nothing. What is left at the end are the incidents.

Two unrelated faults share no sick call, so they stay two incidents and are worked on at the same time.

## 8. Merkle tree

[`ds/merkle.py`](../src/quaymaster/ds/merkle.py) · the audit log · RFC 6962, as in Certificate Transparency

**The question.** An auditor wrote down one hash last month. Is today's log *that* log plus new entries, with
nothing rewritten in between?

**The obvious way** is a hash chain: every entry contains the hash of the one before. It detects changes, but
checking one entry means replaying all of them.

**Instead,** a binary tree of hashes.

* *Inclusion* ("this action is in the log"): the hashes of the siblings on the way up. From the leaf and those, anyone
  can compute the root.
* *Consistency* ("the old log is a prefix of the new one"): the few subtrees from which both roots can be computed.

<!-- measured: merkle -->
**Measured:** 5.4 µs with 100,000 entries. Replaying a hash chain takes 35 ms.
<!-- /measured -->

**Watch out for** a well-known attack: without telling leaves and inner nodes apart, an inner node can be passed off
as an entry. RFC 6962 puts `0x00` before one and `0x01` before the other.

The browser does this check itself, in 70 lines of JavaScript ([`audit.js`](../src/quaymaster/server/static/audit.js)), so it
does not need to trust the server.

## 9. Commit log

[`commitlog.py`](../src/quaymaster/commitlog.py) · telemetry survives a crash · the storage half of Kafka

**The question.** How can thousands of measurements a second be *safely* on disk, when a flush takes milliseconds?

* **Append only.** Writing at the end is the fastest thing a disk can do.
* **`length | crc32 | offset | payload`.** After a power cut the last record may be half written. At the next start
  everything after the last valid checksum is cut off. The checksum covers the offset as well, so that a stale block
  from an older file cannot pass for a record.
* **Sparse index.** One entry every 4 KB instead of one per record: small enough for memory, and never more than 4 KB
  away from what is wanted. Two binary searches, first the segment, then the index.
* **Group commit.** Whoever arrives while a flush is running waits for the *next* one, and that one covers all of
  them. The busier it gets, the more share a flush.

<!-- measured: group-commit -->
**Measured:** with 64 senders at once, 32 batches share a flush, and 3,122 batches a second are on disk before they are acknowledged. One flush for each would allow 341.
<!-- /measured -->

[`test_commitlog.py`](../tests/test_commitlog.py) cuts the power after every single byte and checks that nothing that
had been acknowledged is missing.

## 10. Binary search over a file

[`server/runtime.py: _catch_up`](../src/quaymaster/server/runtime.py) · fast restarts

**The question.** The log holds days of telemetry. After a restart the last hour is needed. Where does it begin?

Records have different lengths, so one cannot jump into the middle of the file by arithmetic. But they have
consecutive *offsets*, and the log can find any offset quickly. So `range(first, end)` is a sorted sequence that
happens to live on disk, and Python's `bisect_left(range(first, end), since, key=time_of_record)` does the rest: about
20 reads for a million batches.

<!-- measured: seek -->
**Measured:** 15 µs with 40 MB on disk. Reading from the start takes 38 ms.
<!-- /measured -->

## 11. Log templates

[`ds/templates.py`](../src/quaymaster/ds/templates.py) · what is *new* in the logs · Drain, He et al., ICWS 2017

**The question.** Which log line has never been there before, when every line contains a different id?

**The obvious way,** comparing each line with every known pattern, gets slower with each pattern.

**Instead:** a tree of fixed depth. A line goes to a leaf by its number of words and its first word, and is compared
only with the handful of patterns there. If enough words agree it belongs to that pattern, and words that differ
become `<*>`.

<!-- measured: templates -->
**Measured:** 21 µs with 724 patterns. Comparing with every pattern takes 469 µs.
<!-- /measured -->

**Watch out for** free text. A service that logs what users type would grow the tree until the process dies. So the
number of patterns is limited, and the least recently seen one goes first: an LRU cache, made of an ordered hash map.

## 12. Inverted index and BM25

[`ds/bm25.py`](../src/quaymaster/ds/bm25.py) · runbooks and past incidents

**The question.** Which runbook or which incident from March looks like this one?

**Instead of** reading all texts: a map from each word to the texts that contain it. A search touches only the words
of the query. BM25 decides the order: a rare word counts for more, the tenth repetition of a word counts for little,
and a long text does not win by being long. The best five come out of a heap (`O(n log 5)`), not out of a full sort.

<!-- measured: bm25 -->
**Measured:** 107 µs with 5,000 texts. Reading them all takes 72 ms.
<!-- /measured -->

**Why not embeddings?** Runbooks are full of exact names, such as `payments` and `ORA-00018`, and exact words are what
an inverted index is best at. It also needs no model, no network and no second database during an outage.

## 13. Token bucket

[`ds/bucket.py`](../src/quaymaster/ds/bucket.py) · one noisy sender must not drown the others

**The question.** Allow bursts, but not a flood, for any number of senders.

**The obvious way,** counting requests per minute, lets twice the limit through at the change of the minute, and
needs a timer that resets the counters.

**Instead:** two numbers per sender, the tokens left and the time of the last visit. When somebody comes, the tokens
that have dripped in since are added first. No timer, no background work. The answer to "no" is not just no but *how
long to wait*, which becomes the `Retry-After` header.

---

## Not here, on purpose

* **Bloom filter, consistent hashing, skip list, B-tree of our own.** Nothing in this system needs them. SQLite brings
  a B-tree, and adding structures for show would be the opposite of design.
* **Heaps for sliding quantiles.** Considered, see [chapter 2](#2-sliding-quantiles).
* **The exact blast radius.** Averages do not contain it. Traces do: the share of traces in which the service occurs.
  Where traces exist, that would be the better number.
