# Quaymaster

**Clearance control for AI agents that touch production.**

AI agents can find the cause of an outage in seconds. Few teams let them fix one, because nobody can say what the next
action will do to users. Quaymaster stands in between. Any agent may look around and propose one action. A gate made of
plain code works out what that action would do to users *right now*, and clears it, holds it for a person, or refuses it.
What is cleared is checked against what users experience, and undone by itself if it did not help.

<picture>
  <source media="(prefers-reduced-motion: reduce) and (prefers-color-scheme: dark)" srcset="docs/images/rescue-dark.png">
  <source media="(prefers-reduced-motion: reduce)" srcset="docs/images/rescue-light.png">
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/rescue-dark.gif">
  <img alt="A rescue, as seen on the bridge. On the left the shop as a sea chart: users at the top, services below, sorted by how many calls away they are. Checkout starts failing. Payments is circled as the likely cause. On the right its rollback is stamped as cleared, with twelve passed checks, then watched, then kept, because users are fine again." src="docs/images/rescue-light.gif">
</picture>

[**Watch five recorded rescues**](https://devdgr8.github.io/quaymaster/replay/), step by step and without installing
anything.

[**Design**](docs/DESIGN.md) · [Decisions](docs/adr/README.md) · [Algorithms](docs/DSA.md) ·
[Benchmarks](docs/BENCHMARKS.md) · [Threat model](docs/THREAT-MODEL.md) · [Operations](docs/OPERATIONS.md)

## Try it

You need [uv](https://docs.astral.sh/uv/getting-started/installation/), and nothing else: no account, no key, no cluster.

```bash
git clone https://github.com/devdgr8/quaymaster && cd quaymaster
```

```bash
uv run quaymaster demo
```

Open the address it prints. You are looking at a simulated shop with 16 services and live traffic. Now break it:

1. **Slow query in inventory.** Users complain about checkout. The cause is two calls further down. It is found, rolled
   back, and a minute later it is proven that this helped.
2. **Ask me first**, then break something else. Now you decide, with the evidence and all twelve checks in front of you.
3. **A reckless agent investigates.** It proposes confident nonsense. Watch what stops it.

## What it achieves

<!-- measured: headline -->
|  | Quaymaster | For comparison |
| --- | --- | --- |
| Incidents that end the way a good engineer would want (320 simulated, 16 kinds) | **100%** | 25% if nobody acts, 8% without the gate |
| User requests that fail during those incidents | **2.1%** | 18.9% if nobody acts |
| Wrong changes by an agent that proposes anything at all | **0** with the gate | 3,976 without it |
| First suspect is the true cause (250 recorded faults in two systems it was never tuned on, [RCAEval](https://github.com/phamquiluan/RCAEval)) | **89%** | 70% for BARO (FSE'24) |
| Broken release on a real Kubernetes cluster: noticed, and the fix proven ([fast settings](docs/BENCHMARKS.md#3-does-it-work-on-a-real-cluster)) | **36 s**, **95 s** |  |
| One round of decisions for 1,000 services, p99, on one core | **106 ms** | every 15 s |
<!-- /measured -->

How this was measured, what the comparison is, and what it does **not** prove: [BENCHMARKS.md](docs/BENCHMARKS.md).

## How it works

```mermaid
flowchart LR
  A["Any agent<br/>Claude, yours, or plain rules"] -- "one typed action<br/>+ evidence" --> G{"Gate<br/>12 checks, no AI"}
  G -- "refused, and why" --> A
  G -- held --> P(["Person on call"])
  P -- "yes: check again" --> G
  G -- cleared --> E["Do it,<br/>exactly once"]
  E --> V{"Are users<br/>better off?"}
  V -- yes --> K["Keep it"]
  V -- no --> U["Undo it"]
```

* **The gate is code, not a prompt.** It never reads the agent's reasons, only the action, the cited evidence and live
  data. An agent that is confused, or talked into something by a log line, can propose what it likes
  ([ADR-1](docs/adr/0001-the-gate-is-code.md)).
* **The blast radius is computed.** From the live call graph: which share of user requests passes through this service,
  how much of it is touched at once, and how much of that still works. *Restart payments* gets a different answer at 3 in
  the morning than during a sale ([algorithm](docs/DSA.md#5-blast-radius-tarjan-and-dynamic-programming)).
* **A crash at any moment does no harm.** The intent is on disk first, and the action's id travels inside the Kubernetes
  patch. Whoever takes over can see what has happened already
  ([ADR-5](docs/adr/0005-the-mark-is-on-the-object.md)).
* **A fix has to prove itself.** If users are not better off soon, it is undone. Prometheus reports averages, so the
  verdict knows how old its numbers are ([ADR-9](docs/adr/0009-numbers-live-in-the-past.md)).
* **History cannot be rewritten.** Every proposal, check, decision and change is a leaf of a Merkle tree, and your browser
  verifies it without trusting the server.
* **No AI needed.** A playbook of plain rules handles the usual cases. If the model is slow, down or over budget, it
  takes over.

## Connect your own agent

Anything that speaks [MCP](https://modelcontextprotocol.io) can use it, and meets the same gate as everyone else:

```bash
claude mcp add --transport http quaymaster http://localhost:8080/mcp/ --header "Authorization: Bearer TOKEN"
```

It gets eight tools: seven to look around, search the past and hand over, and one to propose an action. The demo prints a
token; for a real installation see [Operations](docs/OPERATIONS.md#7-connect-an-agent). The same tools are plain HTTP too.

To let Claude investigate in the demo:

```bash
ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
```

```bash
uv run --extra claude quaymaster demo --agent claude
```

## Guard a real cluster

It is one process with one disk. It needs Kubernetes and Prometheus, and no broker, no database server and no cloud
account. It may touch only what its owners have labelled, and the API server itself refuses everything else.

To see that without risk, build a throwaway cluster with a shop in it (needs Docker, kind, kubectl and Helm), and break it:

```bash
bash e2e/up.sh
```

```bash
uv run --all-extras e2e/drill.py locked-doors bad-release killed-halfway
```

For your own cluster, follow [Operations](docs/OPERATIONS.md). Out of the box nobody is trusted: every proposal waits for a
person, until an agent has earned the right to act alone.

## Where to look

| If you care about | Start here |
|---|---|
| System design | [DESIGN.md](docs/DESIGN.md): requirements, capacity, state machine, 17 ways to break and what happens then |
| Trade-offs | [Nine decisions](docs/adr/README.md), each with what it costs |
| Algorithms | [DSA.md](docs/DSA.md): sliding quantiles, DDSketch, random walk with restart, Tarjan + DP, Merkle tree, BM25, … each measured against the obvious way |
| Agents and LLMs | [`agent/`](src/quaymaster/agent): tool loop, budgets, evidence that must be cited, fallback; [`gate.py`](src/quaymaster/gate.py) |
| Distributed systems | [`executor.py`](src/quaymaster/executor.py), [`commitlog.py`](src/quaymaster/commitlog.py), [`lease.py`](src/quaymaster/infra/lease.py): sagas, group commit, fencing |
| Security | [THREAT-MODEL.md](docs/THREAT-MODEL.md), and the [admission policy](deploy/helm/quaymaster/templates/admission.yaml) |
| DevOps | [Helm charts](deploy/helm), [ArgoCD](deploy/argocd), [Grafana](deploy/grafana), [CI](.github/workflows/ci.yml) that breaks a real cluster |

## How it relates to other tools

**Agents that investigate**, such as [HolmesGPT](https://github.com/HolmesGPT/holmesgpt), are possible users of
Quaymaster, not rivals: it is the part that lets them act.
**MCP gateways**, such as [Traefik's](https://traefik.io/solutions/mcp-gateway), decide *who* may call *which* tool.
Quaymaster decides whether *this* action is safe *now*, and takes it back if it was not. Use both.

## Limits

* Four kinds of action: roll back, restart, scale, flip a flag. No shell, on purpose.
* Deployments are changed, StatefulSets always wait for a person, everything else is left alone.
* It has been tested on a simulator, on recordings of faults in running systems, and on a real cluster, not in years of production.
* The live path to Claude is tested against a stand-in for the API. How much better than the playbook a model would be has
  not been measured.

## Work on it

```bash
uv run --all-extras pytest -n auto
```

```bash
uv run ruff check . && uv run ruff format --check . && uv run --all-extras mypy
```

[Apache-2.0](LICENSE). Made by [Dev Kaushik](https://github.com/devdgr8) with the help of
[Claude Code](https://claude.com/claude-code). The chart typeface is
[B612](src/quaymaster/server/static/fonts/OFL.txt), drawn for aircraft cockpits.
