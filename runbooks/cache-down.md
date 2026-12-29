# Cache is down

Signs: the cache stops reporting, services that use it slow down or fail, and load on the database
behind it rises.

1. Restart the cache. It holds copies, so nothing is lost.
2. Expect the database to stay busy for a minute or two while the cache fills up again.
3. If the database is close to its limits, warn its owners before the restart.
