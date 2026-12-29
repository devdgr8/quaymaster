# 9. Every measurement says how far it lives in the past

**Status:** accepted, after a drill on a real cluster went wrong

## Context

The simulated shop reports every instant exactly. Every test and every benchmark passed. Then, on a real
cluster, the *right* rollback was undone:

    29.4 s  [action.verifying] roll back web
    44.6 s  [action.undone]    roll back web: made web worse: 60.3% -> 88.7% of requests bad

Nothing had got worse. Prometheus answers `rate(...[30s])` with an average over the last 30 seconds. When the
rollback was applied, those averages had seen the trouble for only part of their window. For another while they
went on rising, and the executor held its own change responsible.

Feeding averages into the simulator showed that this was not the only place. A crashed cache was given up on,
because its last good numbers were still in every average. A rush of traffic was not recognised, because the CPU
*looked* half idle. Three of sixteen faults were no longer handled at all.

## Decision

The detector is told how many seconds a measurement averages over (`lag`, taken from `prometheus.window`), and
whoever draws a conclusion from "it did not get better" or "there is nothing to see" waits that long:

* A change is called harmful, or useless, only by numbers that tell about nothing but the time since it took
  effect. *Improvement* needs no such wait: old trouble in the average can hide it, but not invent it.
* While most of an average is still from before the change, a rising number raises the yardstick instead.
* An agent cannot give up before the picture is complete. It may *act* earlier if it already knows enough.
* Two signals do not lag, and are used: callers see failed calls that the callee never hears of, and Kubernetes knows at
  once when no replica is ready.

The simulator, the tests of all sixteen faults and the chaos benchmark now see averages, too.

## Consequences

* In the chaos benchmark the same system ends 81% of incidents well when it is not told about the lag, and
  100% when it is.
* Harm is noticed later than before, by one averaging window. A shorter window makes everything faster and every number
  noisier; one minute is the default, four times the scrape interval is the minimum that works.
* The lesson for the project: a simulator proves only what it simulates. Every drill on the real cluster is there to find
  what it leaves out.
