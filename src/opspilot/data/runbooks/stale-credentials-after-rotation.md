---
id: stale-credentials-after-rotation
title: Authentication failures after a secret rotation
tags: authentication, auth, password, credential, secret, rotation, rotated, 401, 403, access denied, env, restart, airflow, warehouse, login
---

# Authentication failures after a secret rotation

## When this applies

- A client starts failing with authentication errors shortly after a secret was rotated.
- The client reads the secret from environment variables, which are fixed at pod start.
- The server side has already picked up the new secret.

## When it does not apply

- The secret itself is wrong (the server rejects fresh clients too).

## Steps

1. Compare the secret version the failing pods started with against the current version.
2. Rolling restart the consuming workload so new pods read the current secret.
3. Re-run the failed work and confirm it authenticates.

## Cautions

- A rolling restart interrupts in-flight tasks. Schedulers such as Airflow will retry them.

## Follow up

- Mount secrets as files with hot reload, or have the rotation job trigger a rollout.
