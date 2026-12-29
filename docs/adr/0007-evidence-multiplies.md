# 7. A service needs evidence against itself before anything else counts

**Status:** accepted

## Context

Three hints help to find the cause of an outage: what misbehaves, where it sits in the call graph, and what
changed recently. Adding them up looks natural and goes wrong in a typical way: a healthy service that was
released a minute ago collects enough points to be blamed for somebody else's crash.

## Decision

    score = own evidence x (1 + 0.6 x position in the graph + 0.6 x nearness of a change)

*Own* evidence is what remains after subtracting everything a service's callees explain. It multiplies the
rest, so a service without trouble of its own scores zero, however suspicious it looks.

## Consequences

* The scenario `decoy-deploy` releases a harmless version of one service just before another one breaks. The
  harmless one is not accused.
* A third hint, *who went wrong first*, was built, measured and **removed**: over 1,169 simulated incidents it
  was right 6 times where the others were wrong, and wrong 11 times where the others were right. It sounded
  sensible. It was noise.
* Ranking uses no training data, so it works on the first day and can explain itself in words. A learned model
  would need labelled outages, which hardly anybody has.
