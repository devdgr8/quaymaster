# Errors or latency right after a release

Signs: one service fails or slows by itself, its callers complain, and it was deployed within the hour.
Its logs usually show a new error pattern that was not there before.

1. Check that the released service is sick on its own account. Many services are deployed every hour,
   so timing alone proves nothing.
2. Roll it back. Do not restart it: the same code starts again. Do not add replicas: they fail too.
3. If the release ran a database migration that old code cannot read, do not roll back. Escalate to
   the owning team and say so.
