# Memory climbs until the service is killed

Signs: memory use rises steadily whatever the traffic does, and restarts repeat at a regular interval.

1. If it began with a release, roll that release back.
2. If there is no recent release, restart the service to buy time. That is a pause, not a repair: hand
   the leak to the owning team with the memory curve.
