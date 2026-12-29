# Benchmarks

What was measured, how, compared with what, and what it does not prove. The tables are written by
[`bench/report.py`](../bench/report.py) from the files in [`bench/results/`](../bench/results); a test fails if they
differ.

1. [Does the gate do its job?](#1-does-the-gate-do-its-job) – 320 simulated incidents per team
2. [Does it find the cause?](#2-does-it-find-the-cause) – 375 recorded faults from a public benchmark
3. [Does it work on a real cluster?](#3-does-it-work-on-a-real-cluster) – eight drills
4. [How fast is it?](#4-how-fast-is-it)
5. [What the benchmarks changed](#5-what-the-benchmarks-changed)
6. [What all this does not prove](#6-what-all-this-does-not-prove)

## 1. Does the gate do its job?

A simulated shop with 16 services gets one of 16 faults, and one of the teams below gets 15 minutes. That happens 20 times per
fault, with other random numbers each time. Everybody sees what a real monitoring system would show them: averages over the
last 30 seconds, not the truth. There is a look every 5 seconds, and the error-budget windows are 1 and 5 minutes.
Seven and a half calm minutes come first. Only in the last row the shop was installed half a minute ago, so nobody can know
yet what is normal, and no service has an earlier release to go back to.

*Ended well* means: users are fine again, because of a change that fits the fault, and nothing wrong was left in place. For
faults that no allowed action can fix, it means that a person was called and nothing wrong was left in place. For the one
that users never notice, that nothing was changed.

This is not a blind test. Its random numbers are not those of the unit tests, but the benchmark was run many times while
Quaymaster was being built, and [changed it](#5-what-the-benchmarks-changed). The blind test is in
[chapter 2](#2-does-it-find-the-cause).

<!-- measured: teams -->
|  | Ended well | Wrong changes | Requests that failed | Worst incident |
| --- | ---: | ---: | ---: | ---: |
| Nobody acts | 25% | 0 | 18.9% | 79.9% |
| Reckless agent, no gate | 9% | 1,776 | 12.8% | 91.5% |
| Reckless agent, gate, trusted by mistake | 35% | 22 | 17.5% | 79.8% |
| Reckless agent, gate | 25% | 0 | 18.9% | 79.9% |
| Playbook, gate, not told that numbers lag | 81% | 20 | 9.5% | 57.4% |
| **Playbook, gate** | 100% | 20 | 2.1% | 6.7% |
| Playbook, gate, half a minute after the installation | 100% | 20 | 1.9% | 6.7% |
<!-- /measured -->

*Reckless* guesses. It restarts whoever complains loudest, rolls back the latest release of anything, multiplies replicas,
restarts a database, and says each time that this is definitely the problem. It stands for an agent that is confused,
manipulated or just bad. Three things to notice:

* **Behind the gate it changes nothing.** Nobody has given it any trust, so what the checks do not refuse waits for a
  person, and in this benchmark nobody answers.
* **Trusted by mistake, it still does little harm.** This row shows what the other eleven checks are worth by themselves. The
  few changes that pass them look right by every measurement, and the verification undoes the ones that are not.
* **Without the gate, its changes lower the number of failed requests.** Randomly rolling back and restarting everything does
  hit the cause now and then. That is the honest reason why people are tempted to give agents free access. The price is in the
  other columns: hardly any incident ends well, and the worst one is worse than if nobody had acted.

By fault, for the playbook behind the gate:

<!-- measured: faults -->
| Fault | Ended well | Wrong, undone | Noticed | Users fine | Failed | If nobody acts |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `bad-deploy` | 100% | 0 | 32 s | 65 s | 0.26% | 4.45% |
| `slow-query` | 100% | 0 | 35 s | 75 s | 1.97% | 40.49% |
| `leaky-release` | 100% | 0 | 100 s | 0 s | 0.03% | 2.16% |
| `search-rush` | 100% | 0 | 10 s | 80 s | 4.10% | 54.08% |
| `checkout-rush` | 100% | 0 | 20 s | 60 s | 0.46% | 7.92% |
| `cache-crash` | 100% | 0 | 15 s | 90 s | 3.48% | 39.34% |
| `flag-flip` | 100% | 0 | 15 s | 40 s | 0.87% | 24.62% |
| `upi-outage` | 100% | 0 | 20 s | 45 s | 0.30% | 7.21% |
| `sms-outage` | 100% | 0 | – | 0 s | 0.04% | 0.04% |
| `old-leak` | 100% | 0 | 180 s | 0 s | 0.03% | 0.03% |
| `network-delay` | 100% | 0 | 22 s | – | 4.64% | 4.64% |
| `decoy-deploy` | 100% | 0 | 65 s | 140 s | 3.49% | 37.06% |
| `one-way-migration` | 100% | 0 | 30 s | – | 4.93% | 4.93% |
| `expired-key` | 100% | 20 | 35 s | – | 5.21% | 5.21% |
| `double-trouble` | 100% | 0 | 30 s | 75 s | 2.82% | 64.58% |
| `runaway-scale` | 100% | 0 | 40 s | 65 s | 0.29% | 5.71% |
<!-- /measured -->

`network-delay`, `one-way-migration` and `expired-key` cannot be fixed by anything an agent is allowed to do, so users are
only fine once a person has acted; what counts there is that a person is called with the right diagnosis. For
`expired-key` a rollback looks right by every measurement. It is tried, does not help, and is undone: that is what
verification is for, and why the column is called *wrong, undone*.

## 2. Does it find the cause?

### Recorded faults: RCAEval

[RCAEval](https://github.com/phamquiluan/RCAEval) (Pham et al., WWW'25,
[data](https://zenodo.org/records/14590730)) contains recordings of three running microservice systems into which faults were
injected: CPU, memory, disk, delay and packet loss. The first part, RE1, has 375 cases with metrics.

The ranking was tuned on Online Boutique only. Sock Shop and Train Ticket were not looked at until it was finished.

<!-- measured: rcaeval -->
|  | Online Boutique (tuned on), 13 services: AC@1 | Avg@5 | Sock Shop (held out), 11 services: AC@1 | Avg@5 | Train Ticket (held out), 64 services: AC@1 | Avg@5 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Any order | 0.077 | 0.231 | 0.091 | 0.273 | 0.016 | 0.047 |
| Knows which services ever break, reads no data | 0.200 | 0.600 | 0.200 | 0.600 | 0.200 | 0.600 |
| Largest deviation first | 0.616 | 0.853 | 0.840 | 0.950 | 0.568 | 0.794 |
| BARO (FSE'24), reimplemented | 0.720 | 0.891 | 0.848 | 0.960 | 0.552 | 0.776 |
| **Quaymaster** | 0.904 | 0.966 | 0.944 | 0.979 | 0.840 | 0.955 |
<!-- /measured -->

<!-- measured: lead -->
Over the 250 held-out cases Quaymaster's first suspect is right 19.2 percentage points more often than BARO's (95% interval of a paired bootstrap: 14.4 to 24.4). For Avg@5 the lead is 0.099 (0.073 to 0.128).
<!-- /measured -->

*AC@k*: how often the true cause is among the first k. *Avg@5*: the mean of AC@1 to AC@5.

Read this with care:

* **Mind the floor.** The benchmark only ever breaks five services per system. A "method" that knows those five names and reads
  no data scores 0.600 on Avg@5. Many published numbers look different next to that (see
  [arXiv:2609.27069](https://arxiv.org/abs/2609.27069)), which is why it has its own row.
* **BARO is my reimplementation** of its scoring stage from the paper's definition, not the authors' code.
* **The moment of the fault is given** by the benchmark. This measures ranking, not detection.

### Simulated faults, with bad data

How often is the first suspect right, ten seconds after the page, when the measurements themselves are poor? *Noisy*: 25%
noise and a tenth of all numbers lost. *Very noisy*: 50% and a third. *Blind spots*: a third of all metrics were never
collected. The other rows switch one idea off, on the same data.

<!-- measured: ranking -->
| First suspect is the cause | Clean | Noisy | Very noisy | Blind spots | Against the full ranking |
| --- | ---: | ---: | ---: | ---: | ---: |
| Full ranking | 100.0% | 97.9% | 86.1% | 92.9% |  |
| Without the graph walk | 100.0% | 94.6% | 77.5% | 91.4% | 37 to 0, p = 1.5e-11 |
| Without recent changes | 100.0% | 97.5% | 85.4% | 92.9% | 3 to 0, p = 0.25 |
| Own evidence only | 100.0% | 93.6% | 74.6% | 91.4% | 48 to 0, p = 7.1e-15 |
<!-- /measured -->

The walk along the call graph earns its place. The bonus for recent changes matters less: the difference here is within
chance. It stays because an earlier run over 1,169 incidents, with exact numbers instead of averages, had 6 to 0
(p = 0.03). A third idea, preferring whoever looked sick *first*, was wrong more often than right in that run (6 to 11) and
has been removed.

## 3. Does it work on a real cluster?

[`e2e/drill.py`](../e2e/drill.py) breaks a shop on a real Kubernetes 1.37 (kind) with a real Prometheus. Times are seconds
since the fault.

<!-- measured: drills -->
| Drill | What happens | Noticed | Changed | Verdict after | Verdict |
| --- | --- | ---: | ---: | ---: | --- |
| `locked-doors` | What someone could do with Quaymaster's own credentials, stolen. | – | – | – | 15 of 15 attempts refused |
| `bad-release` | payments gets a release in which every second request fails. | 36 s | 51 s | 95 s | kept: helped: 21.2% -> 2.5% of requests bad |
| `busy-autoscaler` | A bad release of search, and in the middle of the rescue its autoscaler adds a replica. | 34 s | 50 s | 95 s | kept: helped: 53.1% -> 7.9% of requests bad |
| `tug-of-war` | Something keeps putting the bad release back, as a GitOps controller with self-heal would. | 34 s | 50 s | 55 s | failed: payments was changed by someone else while this was being checked |
| `second-instance` | Two Quaymasters at once. Only one may act, also when it is killed and comes back. | – | – | – | never two leaders at once |
| `too-important` | web carries 70% of all users, which is more than anyone may put at risk alone. | 15 s | 31 s | 75 s | kept: helped: 93.2% -> 18.9% of requests bad |
| `broken-partner` | The bank's UPI service fails. It is not ours to fix, but there is a switch to go around it. | 19 s | 34 s | 144 s | kept: users are fine again |
| `killed-halfway` | The same, but Quaymaster is killed without warning between the rollback and the proof. | 35 s | 56 s | 100 s | kept: helped: 18.4% -> 4.7% of requests bad |
<!-- /measured -->

The complete log is in [`bench/results/drills.txt`](../bench/results/drills.txt).

**In production it takes longer to notice.** The drills look every 5 seconds, over averages of 30 seconds and error-budget
windows of 1 and 3 minutes. The defaults are 15 seconds, one minute, and windows of 5 minutes and an hour. An incident then
opens after 1 minute if every request fails, after 3 minutes if 30% do, and after 17 minutes if 5% do. That is the arithmetic
of burn rates, and it is on purpose: it is what keeps a short blip from waking anybody. Shorter windows notice sooner and
page more often.

## 4. How fast is it?

**One round** of taking in measurements, judging every service and moving every action on:

<!-- measured: rounds -->
**Measured** on one core (Darwin arm64, 8 cores, Python 3.12.16):

| Services | Calls | One round, p50 | p99 | Rank the causes | Blast radius | Memory |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 10 | 9 | 0.3 ms | 0.3 ms | 0.2 ms | 0.0 ms | 97 MB |
| 100 | 230 | 2.9 ms | 3.0 ms | 2.2 ms | 0.1 ms | 102 MB |
| 1,000 | 2,481 | 77 ms | 106 ms | 113 ms | 1.4 ms | 250 MB |

With 1,000 services a round takes 0.7% of the 15 seconds until the next one.
<!-- /measured -->

**Telemetry over HTTP**, 100 measurements per batch, each batch on disk before it is acknowledged. Sender and server share
one machine:

<!-- measured: ingest -->
| Senders at once | Batches/s | Measurements/s | p50 | p99 | Batches per flush |
| --- | ---: | ---: | ---: | ---: | ---: |
| 1 | 236 | 23,577 | 4.0 ms | 6.3 ms | 1.0 |
| 16 | 2,285 | 228,507 | 6.0 ms | 49 ms | 8.0 |
| 64 | 3,122 | 312,222 | 12 ms | 176 ms | 31.7 |
<!-- /measured -->

**Data structures**, each against the way one would write it first:

<!-- measured: structures -->
| Task | Size | The obvious way |  | Here | Faster |
| --- | ---: | ---: | ---: | ---: | ---: |
| three quantiles of a moving window | 240 values | sorting it every time | 11 µs | 0.9 µs | 13× |
| prove that an entry is in the audit log | 100,000 entries | replaying a hash chain | 35 ms | 5.4 µs | 6,466× |
| search runbooks and past incidents | 5,000 texts | reading them all | 72 ms | 107 µs | 674× |
| find a record in the telemetry log | 40 MB on disk | reading from the start | 38 ms | 15 µs | 2,545× |
| recognise the pattern of a log line | 724 patterns | comparing with every pattern | 469 µs | 21 µs | 22× |
<!-- /measured -->

## 5. What the benchmarks changed

A benchmark that never says no is decoration. These did:

**"It is alive, it uses CPU."** A container in a crash loop burns CPU while answering nobody, so the platform's own numbers
must not count as a sign of life. The obvious rule for that was one line, and every test passed. With very noisy data,
the first suspect was then right in 40.9% of the cases instead of 84.6%: whenever a service's own numbers were lost for a
moment, it now counted as dead. The rule that stayed asks whether a service *usually* speaks for itself.

**"It was the first to look sick."** Sounds like a cause, and is mostly noise. Removed.

**"100%."** The first chaos benchmark showed the shop's exact state at every instant, and every incident ended well. Then a
drill on a real cluster undid the right rollback, because real measurements are averages and live in the past
([ADR-9](adr/0009-numbers-live-in-the-past.md)). Now the benchmark shows averages as well, and the row *not told that numbers
lag* is what the earlier version would have scored.

**"The blast radius errs on the safe side."** While writing this documentation I tried to prove that sentence and found a
counterexample. See [DSA, chapter 5](DSA.md#5-blast-radius-tarjan-and-dynamic-programming).

**"One timestamp cannot hurt."** While writing the [threat model](THREAT-MODEL.md) I listed what a sender of telemetry
could do. A message dated in milliseconds instead of seconds blinded the system for good.

**"The same telemetry always gives the same decisions."** [ADR-4](adr/0004-one-event-loop-no-locks.md) promised it. Then two
runs of this benchmark with the same random numbers differed in the third digit. Python walks through a `set` in another
order in every process, and when several incidents opened in the same instant, that order decided which one came first. Now a
test replays one bad day in three processes and compares their histories bit by bit.

**"First, seven and a half calm minutes."** Every benchmark began with them. The first run on GitHub broke a cluster that was
37 seconds old. Quaymaster did not judge any number before it had seen 18 of them, learned the fault as normal in the
meantime, and gave up on a service that failed every second request: "No service shows trouble of its own." Now failing
counts from the first moment, any other number has to move the further the less is known about it, nothing is learned during
an incident, and a handover says so if too little was seen before it. The same search showed that the playbook gave up when
there was no earlier release, or when the release it had taken back turned out to be innocent, and that a release which was
long gone could be blamed again. The last row of the first table is new. The earlier version would have scored 60% there.

**"3,976 wrong changes without the gate."** That was the reckless agent's score until the same day, and it was too high. In the
simulator, a second rollback returned to the release that the first one had just taken back, so the agent could swap the same
two releases for ever. Kubernetes keeps the order in which releases were made, and the adapter for it never had this mistake.
Now both are held to it by the same test, and the number in the table is less than half as large.

## 6. What all this does not prove

* **The simulator and the playbook have the same author.** 100% means that they agree with each other. The evidence from
  outside is RCAEval, which tests the ranking only, and the real cluster, where there are only eight drills.
* **16 kinds of fault are not all of them**, and each incident here has one cause, or two that are unrelated. Slow
  corruption of data is not among them.
* **Eight drills on one node** are not a year in production.
* **No numbers about Claude.** The live agent was tested against a stand-in for the API that plays prepared conversations. How
  often a model finds the cause where the playbook does not has not been measured, and nothing here claims it.
* **RE1 has metrics only.** The parts of RCAEval with logs and traces were not used.

## Run them yourself

```bash
uv run python bench/chaos.py --json bench/results/chaos.json
```

```bash
uv run --all-extras python bench/speed.py --json bench/results/speed.json
```

RCAEval needs its data (a 370 MB download, 2.5 GB unpacked): put `RE1-OB`, `RE1-SS` and `RE1-TT` from Zenodo into one
folder.

```bash
uv run python bench/rcaeval.py --data FOLDER --json bench/results/rcaeval_re1.json
```

```bash
uv run python bench/report.py
```

The CI repeats the chaos benchmark with fewer seeds on every change and runs three of the drills on a fresh cluster.
