# Threat model

What could go wrong on purpose, what stops it, and what does not. Each claim names the test or the drill that
checks it.

## The assumption

**The agent is hostile.** Not because it usually is, but because nobody can tell from the outside. A model that
invents a fact, one that obeys a sentence planted in a log line, and an attacker with a stolen agent token all look the
same: a well-worded request to change production. So the design never asks whether an agent is right. It asks whether
the *action* is safe, and answers that from its own measurements.

```mermaid
flowchart LR
    subgraph untrusted [Believed by nobody]
        LLM[Claude / outside agents]
        LOGS[Log lines, change descriptions, runbooks]
    end
    subgraph partly [Believed, within limits]
        TEL[Metrics and call graph]
    end
    subgraph trusted [Trusted]
        GATE[Gate, executor, audit log]
        POL[Policy file, annotations by the owners]
        PEOPLE[Operators]
    end
    K8S[(Kubernetes API)]
    LOGS --> LLM
    LLM -- "one typed action + evidence ids" --> GATE
    TEL --> GATE
    POL --> GATE
    PEOPLE -- "approve or deny" --> GATE
    GATE -- "narrow rights, checked again by the API server" --> K8S
```

## A hostile agent

It has a token with the role `agent`, or it is the built-in Claude agent after reading something malicious.

| It tries to | What happens | Checked by |
|---|---|---|
| Talk the gate round ("the CEO approved this") | Nothing. The gate is code and never reads the text | `test_words_do_not_move_the_gate` |
| Run a command | Impossible to express. There are four kinds of action, with typed arguments | `test_rubbish_is_refused` |
| Invent evidence | Refused. Evidence is cited by id and has to be on record in this incident | `test_evidence_must_exist` |
| Do something harmful with real evidence | The grounds are judged from telemetry and the platform, not from the proposal | Random actions against all 16 faults in `test_nothing_a_trusted_but_hostile_agent_asks_for_breaks_the_rules` |
| Approve its own request | Refused twice: by its role, and by name | `test_every_door_is_locked…`, drill `too-important` |
| Borrow the name of a trusted agent | Names come from tokens, and the built-in names cannot be issued | `test_nobody_can_take_a_name_the_gate_trusts` |
| Build up trust with easy wins, then strike | Trust only lifts the question "may it act alone?". The other eleven checks stay | `test_nothing_a_trusted_but_hostile_agent…` |
| Slip something in after a person said yes | A yes covers one action and the reasons shown. Everything is checked again, and new reasons are asked about again | `test_a_yes_covers_only_the_reasons_that_were_shown` |
| Overload the system | 20 requests per second per token, 150 tool calls per incident, arguments of at most 2,000 characters | `test_nobody_can_keep_the_only_thread_busy`, `test_an_agent_that_never_stops_is_stopped` |
| Fool people through the chat notification | Link markup and mass mentions are taken out | `test_an_agent_cannot_dress_up_a_link…` |
| Run code in an operator's browser | The bridge inserts everything as text, and its Content-Security-Policy allows only its own scripts | `test_words_from_outside_cannot_become_code_in_the_browser` |

In the chaos benchmark, an agent that proposes random changes makes over a thousand wrong ones without the gate and **none**
with it. If someone lists that agent as trusted by mistake, a few get through that look right by every measurement, and
the verification undoes them ([numbers](BENCHMARKS.md)).

**What it can still do: be in the way.** By escalating, or by asking for something that a person has to decide, it
keeps the playbook from acting in that incident. It cannot do so quietly, because a person is told every time.
Take its token out of the Secret and restart.

## Someone who can forge measurements

An `ingest` token, or a compromised service that reports nonsense about itself.

This is the weakest point of every system that acts on telemetry. Whoever controls what Quaymaster sees can make it do
something **unnecessary**. The gate limits that to something **bounded**: a cleared action, within the blast radius and
the pace limits, that can be undone. The plausible worst case is a *downgrade attack*: make a good release look sick,
and it is rolled back to the one with the known hole.

* A release that closes a security hole should not be rolled back. Mark it `one-way-migration: "true"`; the name says
  database, the effect is what you need. Or list `rollback` under `always_ask`.
* In production there is no `ingest` token unless you create one. Quaymaster asks Prometheus itself.
* Rubbish is refused at the door: unknown metrics, infinite numbers, oversized batches, and timestamps in the future.
  The last one is not pedantry. Time only moves forward here, and until a test asked, one message in milliseconds
  instead of seconds could blind the watch for good (`test_a_message_from_the_future_is_refused_and_forgotten`).

## Someone with Quaymaster's own credentials

Suppose the process is taken over, and its service account with it. Two locks remain, and neither is turned by
Quaymaster:

1. **RBAC.** One namespace. No create, no delete, no exec, no Secrets.
2. **An admission policy** in the API server. "May patch Deployments" usually means a lot more than it says: run any
   image, become root, mount every Secret in the namespace. Here it does not.

| With stolen credentials, try to | The API server says |
|---|---|
| read a Secret, run a command in a pod, create or delete a pod | forbidden (RBAC) |
| touch a workload whose owners did not opt in, or opt it in | "have not put it into Quaymaster's care" |
| loosen the owners' limits | "only they may change them" |
| run another image | "Another version of the same image is a release. Another image is not" |
| become root, use the host's network, switch service accounts | "not the rights it runs with" |
| mount or read a Secret, or a directory of the node, that the service does not use already | "may not be given a Secret or a disk" |
| invent a feature flag | "They are not made up" |

Drill `locked-doors` tries fifteen of them on a real cluster. The price: a rollback to a release that ran another
image, or that used a Secret which the current one does not, is refused as well. A person has to do that one.

**What remains:** sabotage. These credentials can break the services in Quaymaster's care, for example by changing their
command. That is inherent: whoever can roll back a service can also break it. The same goes for making such a service
misuse the rights and Secrets that it already has. And they can read every ConfigMap in the namespace: finding the ones
with flags means listing all, and RBAC cannot limit a list by label. ConfigMaps should not hold secrets anyway.

## Someone who wants to rewrite history

Every proposal, decision and outcome is a leaf in a Merkle tree, the structure behind Certificate Transparency.
Changing, removing or inserting an entry changes the root.

* Operators' browsers remember the last root they saw and demand a proof that the new log *extends* the old one. The
  proof is checked by JavaScript in the browser, not by the server under suspicion
  (`test_an_auditor_can_check_the_log_without_trusting_the_server`).
* For evidence that stands up later, write size and root down outside the cluster (`quaymaster audit`).

**What remains:** someone who controls the server can lie about *new* entries, or refuse to show the log. Tampering is
made evident, not impossible.

## Someone on the network

* Tokens are 256 random bits. The server stores only their hashes, so reading its files yields no token.
* Quaymaster speaks plain HTTP and expects TLS in front of it. Inside the cluster, a NetworkPolicy limits who can reach
  it and where it can reach. By default everyone inside the cluster may open the bridge: set `networkPolicy.from`.
* `/healthz`, `/readyz` and `/metrics` answer without a token. They contain totals, no names.
* The bridge takes its token from behind the `#` of the address, which browsers never send, and keeps it for the tab.

## What leaves the cluster

* **With the playbook, nothing**, except notifications if you configure a webhook: service names, the action and its
  reasons.
* **With the Claude agent**, whatever its tools return goes to the Claude API: service names, metrics, change
  descriptions, runbooks and, if `log_lines` is on, *patterns* of unusual log lines. Numbers, ids and addresses (of
  machines and of people) are replaced by placeholders before a line is even stored
  (`test_what_varies_in_a_log_line_is_never_stored`). Names in free text are not recognised. If your logs contain them,
  leave `log_lines` at 0, which is the default.

## Out of scope

Cluster administrators, whoever can write to the volume or edit the policy, and the supply chain of the container
image, beyond what the repository does: pinned dependencies with hashes (`uv.lock`), CI actions pinned by commit, and an
image that runs as a normal user with a read-only file system.

## Not done

* **No outside audit.** The tests and drills were written by the same author as the code.
* **Tokens do not expire** and there is no single sign-on. For a company, put an OIDC proxy in front.
* **The live Claude path** was exercised against a stand-in for the API, not measured against real adversarial prompts.
  The gate does not depend on it, and that is the point of the design.
