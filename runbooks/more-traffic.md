# Traffic jump

Signs: load is well above normal, CPU is high, latency climbs, errors come later. No recent change.

1. Scale the service whose CPU is the limit, not the one that complains the loudest.
2. Count the database connections first: replicas times pool size, added to what is in use.
3. If the database itself is the limit, more replicas make it worse. Escalate.
