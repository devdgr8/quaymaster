# 1. The gate is ordinary code, and its answers can only get stricter

**Status:** accepted

## Context

An agent proposes a change to production. Something has to decide whether that is safe. The tempting
answer is another model: it can read the situation, weigh it, and explain itself. But a model that reads
log lines can be talked to by whoever writes those log lines, and it may answer differently tomorrow.

## Decision

Twelve small functions in [`gate.py`](../../src/quaymaster/gate.py) look at telemetry, at the platform and
at the owners' policy, never at a claim made in the proposal. Each returns *cleared*, *held* (a person
decides) or *refused*. The verdict is the strictest of the twelve: `max()` over an ordered enum.

## Consequences

* No prompt can change the outcome, because no prompt is involved.
* Adding a check can only make the system safer. A check that crashes counts as a refusal.
* Every answer comes with twelve reasons that a person can verify, and they go into the audit log.
* The vocabulary is closed. Four kinds of action exist (`rollback`, `scale`, `restart`, `set_flag`), so
  "delete the database" is not refused; it cannot even be said.
* The price: the gate knows only what somebody taught it. A clever, safe and unusual fix is held for a
  person. That is the right way round for production.

## Alternatives

* **A second model as a judge.** Useful as an *additional* reason to hold. Useless as the only lock.
* **OPA/Rego.** A good language for rules over documents. These rules need a call graph, a trend and an
  error budget, and would mostly have become custom built-ins. The policy *data* stays in one YAML file,
  so moving there later is possible.
* **Kubernetes RBAC alone.** It answers "may this account patch Deployments?", not "how many users does this
  put at risk right now?". It is still there, as the second lock.
