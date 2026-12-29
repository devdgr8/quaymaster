# Database is out of connections

Signs: several services that share one database fail together, connection use is close to 100 %, the
database's own CPU is moderate, and logs say "remaining connection slots are reserved" or "timeout
acquiring a connection from the pool".

1. Find what took the connections. The usual cause is a service that was just scaled up: every replica
   opens its whole pool.
2. Scale that service back down. Never scale up anything that uses the same database.
3. Do not restart the database. Every client reconnects at once, and the outage gets longer.
