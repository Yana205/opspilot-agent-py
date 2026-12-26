---
id: database-connection-exhaustion
title: Database connection pool exhausted
tags: database, postgres, connections, pool, too many connections, timeout, latency, pgbouncer, max_connections
---

# Database connection pool exhausted

## When this applies

- Clients log `too many connections` or pool acquisition timeouts.
- Active connections on the database sit at `max_connections`.

## Steps

1. Confirm active connections are at the limit and find the client holding the most.
2. Restart the leaking client, or lower its pool size.
3. Confirm connections drop and query latency recovers.

## Cautions

- Raising `max_connections` needs a database restart and more memory. Prefer fixing the client.
