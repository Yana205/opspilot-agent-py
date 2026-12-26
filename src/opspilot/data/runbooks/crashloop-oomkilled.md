---
id: crashloop-oomkilled
title: CrashLoopBackOff with OOMKilled
tags: crashloopbackoff, crash, restart, oomkilled, oom, memory, limit, exit code 137, out of memory, pod, container
---

# CrashLoopBackOff with OOMKilled

## When this applies

- Pods are in `CrashLoopBackOff` and the last state is `Terminated: OOMKilled` (exit code 137).
- Memory working set sits just under the container limit before each kill.

## When it does not apply

- The container exits with an application error (missing config, failed migration): read the logs instead.

## Steps

1. Confirm last state `OOMKilled` and note the container memory limit.
2. Find what raised memory use: a new artifact, a larger dataset, a leak in a new release.
3. Either raise the memory limit above the new working set with headroom, or roll back whatever raised it.
4. Confirm all replicas become Ready.

## Cautions

- Check node allocatable memory before raising limits.
- Do not delete healthy pods to "refresh" them: they may be the only ones serving.

## Follow up

- Alert on OOMKilled events, and size limits from measured working set.
