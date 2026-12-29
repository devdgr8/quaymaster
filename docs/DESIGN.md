# Design

How Quaymaster works, why it is built this way, how large it can get, and what happens when things break.
The reasons behind single decisions are in [adr/](adr/README.md), the measurements in
[BENCHMARKS.md](BENCHMARKS.md), the algorithms in [DSA.md](DSA.md).

1. [The problem](#1-the-problem)
2. [What it must do](#2-what-it-must-do)
3. [The whole picture](#3-the-whole-picture)
4. [One incident from start to end](#4-one-incident-from-start-to-end)
5. [The parts](#5-the-parts)
6. [How much it can take](#6-how-much-it-can-take)
7. [What can break, and what happens then](#7-what-can-break-and-what-happens-then)
8. [Growing](#8-growing)
9. [What it does not do](#9-what-it-does-not-do)

## 1. The problem

AI agents can investigate an outage in seconds. Few companies let them *act*, and for good reason. In July 2025 a
coding agent [deleted a production database](https://www.theregister.com/software/2025/07/21/vibe-coding-service-replit-deleted-production-database/719783)
during a code freeze. In April 2026 another one
[deleted a database together with its backups](https://www.tomshardware.com/tech-industry/artificial-intelligence/claude-powered-ai-coding-agent-deletes-entire-company-database-in-9-seconds-backups-zapped-after-cursor-tool-powered-by-anthropics-claude-goes-rogue).
Both had been given instructions that ruled it out. An instruction is not a control.

Today's safeguards answer the question **"may this agent call this tool?"** That is the wrong question. The
same tool call, *restart payments*, is harmless at 3 in the morning and an outage of its own during a sale.
What needs an answer is:

> What will this particular action do to users **right now**, how will we know that it helped, and how do we
> get back if it did not?

Quaymaster sits between agents and production and answers that. An agent, any agent, may read telemetry and
propose one typed action. A deterministic gate decides. What it clears is carried out so that a crash at any
moment does no harm, is checked against what users experience, and is undone by itself if it did not help.

## 2. What it must do

**Functions**

1. Notice that users are hurting, or soon will be, and turn a storm of symptoms into one incident.
2. Rank the likely causes and give reasons a person can check.
3. Let an agent investigate with read-only tools and propose an action, citing evidence.
4. Decide: *cleared*, *held* for a person, or *refused*, always with all the reasons.
5. Carry out what was cleared, verify it, keep it or undo it.
6. Record everything so that nobody can rewrite it unnoticed.
7. Offer the same to outside agents, through MCP and HTTP.

**Qualities.** Each has a target and something that would tell us if we missed it.

| Quality | Target | Checked by |
|---|---|---|
| Safety | No prompt, no agent and no bug in an agent can cause an action the gate did not clear | One code path (`ControlLoop.propose`); [`test_gate.py`](../tests/test_gate.py); a reckless agent in [`bench/chaos.py`](../bench/chaos.py) |
| Exactly once | No action is lost or repeated, wherever the process dies | [`test_crash.py`](../tests/test_crash.py) kills it at every write; the drill `killed-halfway` does it on a cluster |
| One writer | Never two instances acting, even with paused processes and wrong clocks | Fencing epochs; hypothesis tests in [`test_kube.py`](../tests/test_kube.py); the drill `second-instance` |
| Speed | A round takes less than 10% of the interval at 1,000 services | [`bench/speed.py`](../bench/speed.py) |
| Durability | What was acknowledged survives a power cut | [`test_commitlog.py`](../tests/test_commitlog.py) cuts the power after every byte |
| Works without AI | An outage of the model provider must not stop a rescue | The playbook takes over; a circuit breaker; [`test_claude.py`](../tests/test_claude.py) |
| Fails closed | In doubt, nothing is done, and a person is told | See [chapter 7](#7-what-can-break-and-what-happens-then) |

**Not goals:** finding the faulty line of code, replacing dashboards, storing telemetry for the long term,
running arbitrary commands.

## 3. The whole picture

```mermaid
flowchart LR
  subgraph prod["Production"]
    K8S["Kubernetes API"]
    PROM["Prometheus"]
  end

  subgraph qm["Quaymaster, one process"]
    direction TB
    COL["Collector<br/>one look per interval"]
    LOG[("Commit log<br/>telemetry")]
    subgraph loop["Control loop: the only writer"]
      direction TB
      DET["Detect<br/>baselines, SLO burn"] --> INC["Group<br/>one incident per fault"]
      INC --> RANK["Rank causes<br/>call graph walk"]
      GATE{"Gate<br/>12 checks"}
      EXE["Executor<br/>do, verify, undo"]
    end
    DB[("SQLite<br/>state + Merkle audit log")]
    API["HTTP, SSE, MCP"]
  end

  subgraph agents["Untrusted: may read and propose"]
    PB["Playbook"]
    CL["Claude"]
    EXT["Any agent on MCP"]
  end
  P(["Person on call"])

  K8S --> COL
  PROM --> COL
  COL --> LOG --> DET
  RANK -->|"facts with ids"| agents
  agents -->|"one typed action + evidence"| GATE
  GATE -->|cleared| EXE
  GATE -->|held| P
  P -->|"yes / no"| GATE
  EXE -->|"patch with action id and epoch"| K8S
  loop --> DB
  DB --> API --> P
```

The line that matters runs between *agents* and *gate*. Everything on the left of it may be wrong, slow,
confused, or talked into something by a log line. Nothing on the right of it asks a model.

It is one process on purpose. The tool that rescues production must not need a message broker, a database
server and a scheduler to be healthy first ([ADR-2](adr/0002-an-embedded-commit-log.md),
[ADR-3](adr/0003-one-file-for-state-and-audit.md)).

## 4. One incident from start to end

```mermaid
sequenceDiagram
  autonumber
  participant P as Prometheus + Kubernetes
  participant L as Control loop
  participant A as Agent
  participant G as Gate
  participant D as State + audit
  participant K as Kubernetes API

  P->>L: telemetry, flushed to the log first
  L->>L: web burns its error budget 160 times too fast
  L->>D: incident opened
  L->>A: investigate
  A->>L: rank_causes, inspect payments
  L-->>A: payments fails by itself, released 14 s before (E2, E3)
  A->>G: roll back payments, because E2 and E3
  G->>G: 12 checks against live data
  G->>D: cleared, with all 12 reasons
  L->>D: applying: the intent is on disk first
  L->>K: patch: old template + action id + epoch + expected version
  K-->>L: done (or: someone else was faster, so nothing happens)
  L->>D: verifying, with the receipt for the way back
  loop until it helped, or did not
    P->>L: telemetry
  end
  alt users are better off
    L->>D: kept
  else it made things worse, or did not help in time
    L->>K: undo with the receipt
    L->>D: undone, and the agent is asked again
  end
```

An action is a small state machine. Every arrow is one database transaction that also writes the audit
entry.

```mermaid
stateDiagram-v2
  direction LR
  [*] --> cleared
  [*] --> held
  [*] --> refused
  held --> cleared: a person says yes, and it is still safe
  held --> refused: no longer safe
  held --> denied: a person says no
  held --> expired: too late, or the trouble is over
  cleared --> applying: intent on disk
  applying --> verifying: change confirmed
  applying --> stale: someone changed it first
  applying --> failed: the platform refused
  verifying --> kept: it helped
  verifying --> undoing: it did not
  verifying --> failed: someone else changed it meanwhile
  undoing --> undone
  undoing --> failed: a person is needed
```

There are no cycles, so every action ends. There is no "recovery" state either: after a crash the new process
reads the state from disk and simply does the next step, because every step is safe to repeat.

## 5. The parts

### Taking telemetry in

[`collector.py`](../src/quaymaster/server/collector.py) takes one look per interval: what runs (Kubernetes) and
how it is doing (Prometheus), stamped with the same instant, because causes are found by *comparing* services
with each other. Other sources can push to `POST /v1/telemetry` instead.

Each batch goes into the [commit log](../src/quaymaster/commitlog.py) and is acknowledged only when it is on
disk. Whoever arrives during one flush shares the next. If the queue is full the sender gets a `503` with
`Retry-After`: it keeps the data, and memory stays bounded.

### Noticing

Three different questions, three different mechanisms:

* **Are users hurting?** Error-budget burn rate over two windows, as in the Google SRE Workbook
  ([`slo.py`](../src/quaymaster/slo.py)). A person is woken for this and only this.
* **Which services behave unusually?** Every metric of every service is compared with its own recent past:
  the median of now against the median and spread of the last quarter of an hour
  ([`telemetry.py`](../src/quaymaster/telemetry.py)).
  Medians, because one outlier must neither raise nor hide an alarm. The newest samples stay out of the
  baseline, and services in an open incident do not update theirs, so a fault cannot teach the detector that
  it is normal. In the first minutes little is known yet. Failing requests count all the same, because nobody
  has to watch a service to know that it should not fail; any other number has to move the further, the less
  has been seen of it.
* **What is about to run out?** A straight line through the last few minutes of memory. If it is steady, and
  hits the limit within 15 minutes, that is an incident before anybody is hurt.

One fault makes many services look sick. Sick services that call each other are joined with a union-find;
each group is one incident ([`incidents.py`](../src/quaymaster/incidents.py)). Two unrelated faults stay two.

### Finding the cause

The service that complains is usually a victim. So the first step is a subtraction: from each service's
errors and latency, take away what its callees explain. What is left is its *own* trouble. Then

    score = own trouble x (1 + 0.6 x position in the graph + 0.6 x nearness of a recent change)

*Position* comes from a random walk that starts where users hurt and follows sick callees until it reaches a
service whose trouble nobody below it explains. A change or a position alone accuses nobody
([ADR-7](adr/0007-evidence-multiplies.md)). Every suspect comes with its reasons in words and numbers.

### Asking an agent

An agent gets six tools ([`tools.py`](../src/quaymaster/agent/tools.py)). Five read or hand over; one proposes. Agents
from outside get two more, to list the open incidents and to read one. Every fact an agent is shown has an id, and a
proposal has to cite the ids it rests on.

| Agent | What it is | When |
|---|---|---|
| `playbook` | Rules an experienced engineer would try first. No network, no key, milliseconds | The default, and the fallback |
| `claude` | Claude, in a tool loop with a budget of turns and seconds | `agent: claude` |
| anyone else | Whatever speaks MCP or HTTP | With a token of role `agent` |

They all go through one function. The name that decides how far an agent is trusted comes from its token,
never from what it says about itself. An agent earns the right to act alone, one kind of action at a time:
the gate uses the success rate it can be 95% sure of (the lower Wilson bound), so one lucky success out of one
counts as 27% and not as 100% ([`trust.py`](../src/quaymaster/trust.py)).

### Deciding

[`gate.py`](../src/quaymaster/gate.py) runs twelve checks. The strictest answer wins.

| Check | Question |
|---|---|
| `visibility` | Is monitoring live? Without it nobody could tell whether the action helped |
| `scope` | Is the target ours, is it allowed, and is it part of this incident? |
| `citations` | Does the cited evidence exist, and is it about this service? |
| `grounds` | Is this the kind of trouble that this kind of action can fix? |
| `capacity` | Would the new replicas open more connections than the database has left? |
| `reversibility` | Did the release migrate the database one way? |
| `blast_radius` | What share of user traffic is at risk while this happens? |
| `tempo` | Are we thrashing? |
| `conflict` | Is another change in flight that touches the same users? |
| `people` | Is somebody already working on this service? |
| `freeze` | Is there a change freeze? |
| `trust` | Has this agent earned the right to do this alone? |

The blast radius is computed, not guessed:

    risk = share of user requests that pass through the service      (an upper bound, by dynamic programming)
         x share of it that is touched at once                       (one of four replicas: 25%)
         x share of it that still works                              (restarting the dead puts nothing at risk)

A person can overrule *held*, never *refused*. A "yes" covers only the reasons that were shown: the check runs
again at that moment, and if a new reason has come up, the question is asked again. When the trouble ends by
itself, the question is withdrawn.

### Doing it exactly once

There is no way to change Kubernetes and a local file in one transaction. So the order is: write the intent,
make the change with the action's id **inside the same patch**, write down that it happened. If the process
dies in between, the next one finds the id on the object, or does not, and either way knows what to do
([ADR-5](adr/0005-the-mark-is-on-the-object.md)).

The same patch carries the version the gate looked at. If anyone has changed the object since, the API server
refuses the write. Nobody's work is ever overwritten.

### Checking and undoing

*Kept* needs proof: users are fine again, or failures fell to half or less. If it made things worse it is undone,
and if it did not help it is undone when patience runs out. Both verdicts wait until the numbers describe nothing but
the time since the change, because Prometheus reports averages and averages live in the past. A drill on a real
cluster taught us that, by undoing the right fix ([ADR-9](adr/0009-numbers-live-in-the-past.md)).

While monitoring is dark nothing is concluded, and if it stays dark the change is undone. Undoing uses the receipt of
what was there before, and it too refuses if someone else has touched the object since.

### Remembering

State and audit trail are in one SQLite file, so they cannot disagree
([ADR-3](adr/0003-one-file-for-state-and-audit.md)). The audit entries form a Merkle tree. An auditor who
noted yesterday's root needs about 17 hashes out of 100,000 entries to be sure that nothing before it was
rewritten. The page checks this in the browser, without trusting the server.

Resolved incidents, with what worked and what did not, go into the same search index as the runbooks, so the
next similar incident starts with an answer.

## 6. How much it can take

**On paper.** 1,000 services with 8 measurements each, every 15 seconds:

| | |
|---|---|
| Measurements | 8,000 per round, 533 per second |
| Telemetry on disk | about 30 bytes per measurement: 240 KB per round, 1.4 GB per day |
| Kept | 512 MB by default, so about 9 hours; a restart needs one |
| Queries to Prometheus | about 10 per round, whatever the number of services |
| Requests to Kubernetes | 6 per round, answered from the API server's memory |

<!-- measured: rounds -->
**Measured** on one core (Darwin arm64, 8 cores, Python 3.12.16):

| Services | Calls | One round, p50 | p99 | Rank the causes | Blast radius | Memory |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 10 | 9 | 0.3 ms | 0.3 ms | 0.2 ms | 0.0 ms | 97 MB |
| 100 | 230 | 2.9 ms | 3.0 ms | 2.2 ms | 0.1 ms | 102 MB |
| 1,000 | 2,481 | 77 ms | 106 ms | 113 ms | 1.4 ms | 250 MB |

With 1,000 services a round takes 0.7% of the 15 seconds until the next one.
<!-- /measured -->

**What gives way first**, in this order:

1. *Listing pods.* One look per interval is fine for a few thousand pods. Next step: watches
   ([ADR-8](adr/0008-polling-first.md)).
2. *One core.* Next step: one process per cluster or per group of namespaces, never one thread per service.
3. *One disk.* Next step: PostgreSQL for the state and a partitioned topic for telemetry, when somebody runs
   this for many customers.

## 7. What can break, and what happens then

| What breaks | What happens | Proved by |
|---|---|---|
| Quaymaster dies between any two writes | The next process continues from the recorded state. Nothing is done twice, nothing is forgotten | `test_crash.py`, drill `killed-halfway` |
| The change happened, but the answer got lost | It asks again with the same id and gets the original receipt | `test_kube.py` |
| Power cut while writing telemetry | The torn record is cut off at the next start. Everything acknowledged is there | `test_commitlog.py` |
| `fsync` fails | Nothing more is accepted until a restart. A second try could report success for lost data | `test_commitlog.py` |
| Two instances run | One leads. The other watches | drill `second-instance` |
| The leader is paused and wakes up later | Its epoch is too low, and the write is refused | `test_crash.py`, `test_kube.py` |
| Prometheus is down | "Monitoring has gone dark": no conclusions, no actions, people are told | `test_production.py`, `test_control.py` |
| The Kubernetes API is down | It keeps asking for two minutes with the same id, then hands over to a person | `test_crash.py` |
| The model is slow, down, or over budget | The playbook takes over. After three failures the model is not asked for five minutes | `test_claude.py` |
| The model is talked into something | It can only propose, from a list of four kinds of action, and the gate does not read its reasons | `test_gate.py`, `test_claude.py` |
| Telemetry comes in too fast | `503` and `Retry-After`. Memory stays bounded | `test_server.py` |
| The rollout never finishes | Undone after three minutes | `test_control.py` |
| The fix makes it worse | Undone as soon as the numbers describe only the time since: averaging window + three samples | `test_executor.py`, chaos benchmark |
| The numbers lag behind | Everybody who judges by them knows by how much, and waits | `test_executor.py`, all faults in `test_control.py`, drill `too-important` |
| The trouble ends by itself while a person is being asked | The question is withdrawn, so that nobody approves a cure for a healthy system | `test_control.py` |
| A colleague is faster | *Stale*: nothing is done, and the incident is looked at afresh | `test_control.py`, drill `tug-of-war` |
| Someone edits the audit log | The Merkle root no longer matches | `test_ds.py`, `test_control.py` |

## 8. Growing

**Today: one process per cluster.** A StatefulSet with one replica, a disk of 1 GB, and nothing else to
install.

**Next: one team, many clusters.** The unit stays one process per cluster, close to what it guards, so that a
network split cannot separate the rescuer from the patient. What is added is a read-only hub that collects the
events of all of them. The commit log's `read(offset)` is the interface for that.

**A hosted service.**

```mermaid
flowchart LR
  subgraph c1["Customer's cluster"]
    E1["Edge: collector, gate, executor<br/>holds the only credentials"]
  end
  subgraph c2["Another customer's cluster"]
    E2["Edge"]
  end
  subgraph cloud["Hosted"]
    T[["Topic, partitioned by cluster"]]
    W["Ranking and agents<br/>stateless workers"]
    PG[("PostgreSQL<br/>row-level security per tenant")]
    UI["Bridge, audit, reports"]
  end
  E1 -- "outbound only" --> T
  E2 -- "outbound only" --> T
  T --> W --> PG --> UI
  W -. "proposals" .-> E1
```

The gate and the executor stay on the customer's side. The hosted part can propose and nothing more, exactly
like every other agent today. If it were taken over completely, it could still not do anything the customer's
own policy does not allow. That property exists already; moving a component across a network does not change it.

## 9. What it does not do

* It acts on Deployments, StatefulSets are held for a person, and DaemonSets, Jobs and nodes are not covered.
* It ranks from metrics, the call graph, changes and (for small clusters) log lines. It does not read traces.
* A baseline of a quarter of an hour does not know that Monday mornings are busier than Sunday nights. Load is
  therefore never treated as evidence.
* Fixes are limited to four kinds: roll back, restart, scale, flip a flag. That covers what is usually done in
  the first ten minutes. The rest is a person's work, and they get a handover instead of a blank page.
* The live path to Claude is tested against a stand-in that speaks the API's protocol, not in continuous use.
