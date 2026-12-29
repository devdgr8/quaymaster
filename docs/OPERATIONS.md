# Running Quaymaster

From an empty cluster to an agent that may act alone, and what to do when something is wrong.

1. [What it needs](#1-what-it-needs)
2. [Tell it about your services](#2-tell-it-about-your-services)
3. [Install](#3-install)
4. [Let it earn your trust](#4-let-it-earn-your-trust)
5. [Every day](#5-every-day)
6. [Living with autoscalers and GitOps](#6-living-with-autoscalers-and-gitops)
7. [Connect an agent](#7-connect-an-agent)
8. [Watching the watchman](#8-watching-the-watchman)
9. [Data, backups and upgrades](#9-data-backups-and-upgrades)
10. [When something is wrong](#10-when-something-is-wrong)

To try all of this without risk, `e2e/up.sh` builds a cluster on your machine with a shop in it, and
`e2e/drill.py` breaks it in eight ways.

## 1. What it needs

**Kubernetes 1.30 or newer**, for the admission policy that keeps Quaymaster in its lane. It is tested on 1.37.

**Prometheus** with these three kinds of numbers:

| What | Default metric | If yours is called something else |
|---|---|---|
| Requests answered, by service | `http_server_request_duration_seconds` (a histogram) | replace `load`, `failed`, `seconds`, `in_time` |
| Requests sent, by service and callee | `http_client_request_duration_seconds` | replace `calls`, `calls_failed` |
| CPU and memory, by pod | cAdvisor's `container_*` | replace `cores`, `bytes` |

The defaults are the names that OpenTelemetry's HTTP instrumentation produces. Queries are replaced under
`prometheus.queries`; what matters is that the answers keep their labels: `service`, or `service` and
`server_address` for calls. With a service mesh, for example:

```yaml
prometheus:
  queries:
    calls: >-
      sum by (service, server_address) (label_replace(label_replace(
        rate(istio_requests_total{reporter="source"}[$window]),
        "service", "$$1", "source_workload", "(.*)"), "server_address", "$$1", "destination_workload", "(.*)"))
```

(`$window`, `$match` and `$objective` are filled in. A dollar sign that Prometheus should see is written twice.)

The calls between services are not optional. Without them there is no way to tell a cause from its symptoms, or to
know how many users a service carries.

## 2. Tell it about your services

Quaymaster sees only what its owners put into its care, and what they allow is written on the object itself, next to
the code it describes and reviewed with it.

```yaml
kind: Deployment
metadata:
  name: payments
  labels:
    quaymaster.dev/managed: "true"         # without this label it does not exist for Quaymaster
  annotations:
    quaymaster.dev/connects-to: "postgres=20"
    quaymaster.dev/max-replicas: "12"
```

| Annotation (`quaymaster.dev/…`) | Meaning | If left out |
|---|---|---|
| `entry-share` | Share of user traffic that enters here, 0 to 1. All of them should add up to 1 | 0: not user-facing |
| `min-replicas`, `max-replicas` | Limits for scaling | 1 and 10 |
| `connects-to` | Databases and the connections each replica opens: `postgres=20,redis=5` | no limit is checked |
| `max-connections` | On a database: how many it accepts | no limit is checked |
| `kill-switches` | Flags that are safe to flip in an incident, comma-separated | flipping needs a person |
| `protected` | `"true"`: a person decides everything | `"false"` |
| `stateful` | `"true"`: it holds data, a person decides everything | true for StatefulSets |

Three more things live elsewhere:

* **Feature flags** are keys with the value `"true"` or `"false"` in a ConfigMap with the label
  `quaymaster.dev/flags-for: payments`. Name that ConfigMap in the chart's `flagConfigMaps`, or it cannot be written.
* **A release that must not be rolled back**, because it changed the database one way, says so on its pod template:
  `quaymaster.dev/one-way-migration: "true"`. The gate then refuses the rollback, whoever asks.
* **The release's name** on the bridge is the pod label `app.kubernetes.io/version`, or else the image tag.

**Log lines** are not read unless you set `settings.kubernetes.log_lines`, the number of lines per service and round. An
unusual line often names the cause, but each round then costs one request per service, so it is meant for clusters of a few
dozen services. For more, let your log pipeline send to `POST /v1/telemetry`.

An annotation that makes no sense, such as `max-replicas: "many"`, is not ignored. It was probably meant to forbid
something, so until it is fixed a person decides everything about that service.

> `quaymaster.dev` is only a prefix, as Kubernetes asks for one. The project does not own a domain of that name.
> The prefix is defined once, as `DOMAIN` in [`workload.py`](../src/quaymaster/infra/workload.py), and used in the
> chart's admission policy.

## 3. Install

```bash
docker build -t registry.example.com/quaymaster:0.1.0 . && docker push registry.example.com/quaymaster:0.1.0
```

Create a token for every person and every program. Only hashes are stored in the file, so keep what is printed:

```bash
uv run quaymaster token asha operator --file tokens.yaml
```

```bash
kubectl create namespace quaymaster && kubectl -n quaymaster create secret generic quaymaster --from-file=tokens.yaml
```

| Role | May |
|---|---|
| `viewer` | look at everything |
| `ingest` | send telemetry, and read nothing |
| `agent` | read incidents and propose actions, never approve one |
| `operator` | look, approve and deny. Give this to people only |

The same Secret can hold `webhook` (where to send notifications), `prometheus-token` and `anthropic-api-key`.

```bash
helm install quaymaster deploy/helm/quaymaster --namespace quaymaster \
  --set image.repository=registry.example.com/quaymaster --set watch=shop \
  --set settings.prometheus.url=http://prometheus.monitoring:9090
```

Then ask whether it can see enough. This changes nothing:

```bash
kubectl -n quaymaster exec quaymaster-0 -- quaymaster check --config /etc/quaymaster/quaymaster.yaml
```

It lists every service with its release, the way back, its share of the users and the metrics it found, and names
every problem: a missing right, a service without traffic, entry shares that do not add up. Go on when it says
`Ready to serve`.

```bash
kubectl -n quaymaster port-forward service/quaymaster 8080:80
```

The bridge is at `http://localhost:8080/#TOKEN`. The token comes after the `#`, a part of the address that browsers
never send, so it ends up in no log. To offer the bridge to a team, put an ingress with TLS in front of it.

## 4. Let it earn your trust

Out of the box nobody is trusted, so nothing happens without a person. Every incident is investigated, and every
proposal waits with its reasons, the evidence and the twelve checks.

1. **Weeks 1 and 2: everything asks.** Approve or deny. Each time, ask yourself whether you would have done the same.
2. **Then let the record decide.** An agent that nobody listed as trusted earns the right to act alone, one kind of
   action at a time: five good rollbacks in a row, or nine good ones out of ten. A denial, a refusal and an undone
   change count against it. `GET /v1/trust` shows where everyone stands.
3. **Or decide yourself**, with `trusted_agents: [playbook]`.

What always asks, whoever proposes it: databases, protected services, `always_ask` kinds, freezes, and everything that
puts more than `max_blast_radius` of the users at risk. For an agent that has never been watched, start with 0.2.

A sale or an audit is a freeze. During one, a person decides everything:

```yaml
policy:
  freezes:
    - {start: 2027-01-24T00:00:00+05:30, end: 2027-01-27T00:00:00+05:30, reason: Republic Day sale}
```

## 5. Every day

**Deciding.** A proposal that waits shows *why* it waits. Approving covers exactly the reasons shown: all checks run
again at that moment, and if something new speaks against it, you are asked again. A question that nobody answered for
15 minutes, or whose trouble ended by itself, disappears.

**Notifications** go to `$QUAYMASTER_WEBHOOK` and are few on purpose: your decision is needed, someone has to take
over, something was undone, it is over.

**The audit log** can be checked without trusting Quaymaster. Write down its size and root now and then, somewhere else:

```bash
kubectl -n quaymaster exec quaymaster-0 -- quaymaster audit /data/state.db
```

Later, the same command with `--size` and `--root` proves that those first entries are still what you saw. The bridge
checks the same thing in your browser each time it is open.

**Settings that belong together:**

| Setting | Rule |
|---|---|
| `interval` | How often to look. No faster than Prometheus scrapes |
| `prometheus.window` | At least four scrape intervals. Verdicts wait for it to pass ([ADR-9](adr/0009-numbers-live-in-the-past.md)), so longer means steadier but slower |
| `slo.short`, `slo.long` | Both must burn faster than `page_at` to open an incident. The short one must cover four intervals. With the defaults an outage is noticed after 1 minute, and 5% of failing requests after 17 ([why](BENCHMARKS.md#3-does-it-work-on-a-real-cluster)) |
| `prometheus.objective` | A request slower than this is a bad one. It must be a bucket of your histogram |

## 6. Living with autoscalers and GitOps

**HorizontalPodAutoscaler.** Quaymaster sees it, never scales what it controls, and does not take its scaling for the
cause of an incident.

**ArgoCD, Flux.** A rollback changes the cluster and not the Git repository. With self-heal on, the controller puts
the bad release straight back. Quaymaster notices within seconds, does not fight over it and calls a person. But the
incident goes on for as long as that takes. So:

* Switch **self-heal off** for guarded services. Automatic sync on new commits is fine.
* Ignore `spec.replicas`, as you would with an autoscaler.
* After a rollback, revert the commit too. Until then the application shows as *OutOfSync*, which is the truth.

[`deploy/argocd/shop.yaml`](../deploy/argocd/shop.yaml) is a complete example. ArgoCD's `managedFieldsManagers` looks
like a way to keep self-heal and is not: removing an environment variable leaves no managed field behind, so ArgoCD
would still put it back.

**History.** A rollback goes to the newest earlier release whose *content* differs. Restarts, which leave ReplicaSets
with the same content, are skipped. Keep `revisionHistoryLimit` at 3 or more. Once Quaymaster has rolled a service back,
going back even further waits for a person, until something new is released.

## 7. Connect an agent

**Claude Code, or anything else that speaks MCP.** Create a token with the role `agent`. The name you give it is what
appears in the audit log and what earns trust.

```bash
claude mcp add --transport http quaymaster https://quaymaster.example.com/mcp/ --header "Authorization: Bearer TOKEN"
```

**The built-in Claude agent.** Set `settings.agent: claude` and put `anthropic-api-key` into the Secret. It gets the
same tools as every other agent and meets the same gate. If the API cannot be reached, the playbook takes over. The
model it uses needs an organization with 30-day data retention; it does not work under zero data retention.

**Without MCP.** Each tool is also `POST /v1/tools/{name}`. The OpenAPI description is at `/docs`.

## 8. Watching the watchman

Quaymaster reports on itself at `/metrics` (totals only and no names, so no token is needed), and the chart brings the
alerts and a `ServiceMonitor` for the Prometheus Operator: `--set monitoring.alerts=true --set
monitoring.serviceMonitor=true`. The Grafana dashboard is [`deploy/grafana/quaymaster.json`](../deploy/grafana/quaymaster.json).

| Alert | What it means | What to do |
|---|---|---|
| `QuaymasterDown` | Nobody holds the lease. Nothing will be cleared; production itself is not affected | Look at the pod. If its node is gone for good, delete the Node object: Kubernetes does not move a StatefulSet's pod on a mere suspicion |
| `QuaymasterBlind` | Prometheus or the API server does not answer. Running changes are undone if it stays that way | Fix that source first |
| `QuaymasterFailing` | A round of telemetry could not be handled | The log has the traceback. Please report it |
| `QuaymasterActionFailed` | A change could neither be finished nor undone | Look at the object by hand. Its `last-action` annotation says what was there before |
| `QuaymasterWaiting` | A proposal has been waiting for a person for 5 minutes | Decide |

`/readyz` tells the same story in words. It is not used as the readiness probe: Kubernetes would then take the bridge
away at the moment it is needed most.

## 9. Data, backups and upgrades

Everything is on one volume:

| Path | What | If it is lost |
|---|---|---|
| `/data/state.db` | Incidents, actions and the audit log (SQLite) | History and earned trust are gone. Unfinished changes stay as they are, marked on their objects |
| `/data/telemetry/` | The last 512 MB of measurements | What is normal is learned again: a first idea takes 2 minutes, the full picture 15 |

Back up `state.db`; everything else can be learned again:

```bash
kubectl -n quaymaster exec quaymaster-0 -- python -c "import sqlite3; sqlite3.connect('/data/state.db').execute(\"VACUUM INTO '/data/backup.db'\")"
```

**Upgrades** are a `helm upgrade`. The pod is replaced, reads its state, replays the telemetry and continues, also with
a change that was half done. While that takes (a few seconds) nothing is cleared, and nothing else in the cluster
notices.

**More than one replica** gives you a standby, not more capacity: only the holder of the lease acts, and each has its
own disk. Drill `second-instance` shows it. For most teams one replica and a fast restart is the better choice.

**Uninstall** with `helm uninstall quaymaster -n quaymaster`. What it had changed stays as it is. The volume and the
`last-action` annotations remain, and neither does anything.

## 10. When something is wrong

| You see | Likely cause | Do |
|---|---|---|
| A service is missing on the bridge | No `quaymaster.dev/managed: "true"` label, or no traffic yet | `quaymaster check` |
| "the blast radius is unknown" | No service has an `entry-share` | Annotate the services users reach first |
| Everything is held: "… changed … during this incident" | A person, or a controller, is changing the same service | Intended. Let one of you finish |
| Scaling is refused: "an autoscaler sets the replicas" | There is an HPA | Raise its `maxReplicas` instead |
| "did not mark … as safe to flip in an incident" | The flag is not in `kill-switches` | Add it, if flipping it in a hurry really is safe |
| The right change was undone, "did not help" | Users did not recover within 90 seconds + one averaging window | Was it slow to start? Is the objective realistic? |
| A flag was flipped and undone, "did not help" | The kubelet takes up to 75 seconds to refresh a ConfigMap, and your service may cache it on top | Raise `flag_delay` |
| Incidents open for nothing | The objective is stricter than reality | Compare `slo.objective` with what the last month looked like |
| No incident although users complain | They are not counted | Does `load` include that service, and is its `entry-share` above 0? |

If it gets in your way in the middle of an outage, stop it. Production does not depend on it:

```bash
kubectl -n quaymaster scale statefulset/quaymaster --replicas=0
```
