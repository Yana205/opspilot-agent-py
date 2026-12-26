---
id: node-disk-pressure
title: Node DiskPressure and evictions
tags: disk, diskpressure, node, ephemeral storage, eviction, evicted, logs, log volume, debug, filesystem, kubelet, prune
---

# Node DiskPressure and evictions

## When this applies

- A node reports `DiskPressure=True` and the kubelet is evicting pods for ephemeral storage.

## Steps

1. Identify the top ephemeral storage consumers on the node (container logs, emptyDir volumes, images).
2. Stop the writer first. If it is log volume, revert the log level on the offending workload.
3. Reclaim space by pruning rotated container logs on the node.
4. Confirm DiskPressure clears and evictions stop.

## Cautions

- Pruning without stopping the writer only buys minutes. Both steps are needed.
- Do not drain the node while evictions are in progress unless disk is above 97%.

## Follow up

- Set container log size limits, and make temporary debug logging expire on its own.
