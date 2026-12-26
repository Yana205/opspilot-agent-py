---
id: hpa-capacity-saturation
title: Service saturated, autoscaler at its ceiling
tags: latency, cpu, saturation, hpa, autoscaler, scalinglimited, maxreplicas, traffic, surge, queue, timeout, capacity, replicas
---

# Service saturated, autoscaler at its ceiling

## When this applies

- Latency or timeouts rise together with request rate.
- CPU utilization is near the limit on every pod, pods are Running with no restarts.
- The HPA shows `ScalingLimited`: desired replicas is higher than `maxReplicas`.

## When it does not apply

- A dependency is slow (check its latency first).
- Errors carry a stack trace from a new release (use the bad deploy runbook).

## Steps

1. Confirm the HPA is at `maxReplicas` and that desired replicas is higher.
2. Check that dependencies (databases, downstream APIs) have headroom for more replicas.
3. Scale the workload to at least the desired replica count, raising the ceiling. Add one or two replicas of headroom.
4. Watch p99 latency and CPU for 10 minutes.

## Cautions

- More replicas means more database connections. Check connection headroom first.
- Scaling out does not fix a slow dependency: it makes it worse.

## Follow up

- Review why the ceiling was set where it was, and alert on `ScalingLimited`.
