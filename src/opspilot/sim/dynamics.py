"""The parts of a scenario that depend on which actions were applied.

Most fixture data is static JSON. Two things are functions of the applied
remediation actions and are easier to read as Python than as data:

* the Kubernetes state of each workload (pods, limits, autoscaler status)
* two metrics whose recovered value follows the applied action

Everything here is a hand port of the matching TypeScript fixture code.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from opspilot.schemas import RemediationAction

Applied = list[RemediationAction]
K8sBuilder = Callable[[Applied, bool], list[dict[str, Any]]]


def _first(applied: Applied, action: str, target: str | None = None) -> RemediationAction | None:
    """The first applied action of a type (and target), or None."""
    for item in applied:
        if item.action == action and (target is None or item.target == target):
            return item
    return None


# ---------------------------------------------------------------------------
# Metrics whose recovered value depends on the action
# ---------------------------------------------------------------------------


def _checkout_replicas(applied: Applied) -> float:
    scale = _first(applied, "scale_workload")
    return float(scale.replicas) if scale and scale.replicas else 4.0


def _reco_memory(applied: Applied) -> float:
    return 2340.0 if _first(applied, "set_memory_limit") else 640.0


# Keyed by (scenario id, service, metric).
RECOVERED_TO: dict[tuple[str, str, str], Callable[[Applied], float]] = {
    ("checkout-latency", "checkout-api", "replicas"): _checkout_replicas,
    ("crashloop", "recommendation-svc", "memory_working_set_mb"): _reco_memory,
}


# ---------------------------------------------------------------------------
# Kubernetes state per scenario
# ---------------------------------------------------------------------------


def _pod(name: str, **extra: Any) -> dict[str, Any]:
    """A healthy running pod; pass keyword arguments to override or add fields."""
    return {"name": name, "status": "Running", "ready": "1/1", "restarts": 0, **extra}


def _checkout_latency(applied: Applied, recovered: bool) -> list[dict[str, Any]]:
    scale = _first(applied, "scale_workload", "checkout-api")
    replicas = scale.replicas if scale and scale.replicas else 4
    if recovered:
        hpa: dict[str, Any] = {
            "min_replicas": 2,
            "max_replicas": replicas,
            "current_replicas": replicas,
            "desired_replicas": replicas,
            "target_cpu_pct": 60,
            "current_cpu_pct": 55,
            "condition": "ScalingActive",
        }
    else:
        hpa = {
            "min_replicas": 2,
            "max_replicas": 4,
            "current_replicas": 4,
            "desired_replicas": 9,
            "target_cpu_pct": 60,
            "current_cpu_pct": 97,
            "condition": "ScalingLimited: the desired replica count is more than the maximum replica count",
        }
    suffixes = ["x2kq", "p8wn", "m4vt", "r7ja", "c9de", "h3lb"]
    pods = [
        _pod(
            f"checkout-api-6d5f9c-{suffixes[i]}",
            age="6h11m" if i < 4 else "9m",
            version="v5.12.3",
            notes="cpu 54% of limit" if recovered else "cpu 97% of limit (throttled)",
        )
        for i in range(min(replicas, 6))
    ]
    return [
        {
            "target": "checkout-api",
            "kind": "Deployment",
            "namespace": "shop",
            "spec": {
                "image": "checkout-api:v5.12.3",
                "replicas": replicas,
                "resources": {"cpu_limit": "1000m", "memory_limit": "1Gi"},
            },
            "hpa": hpa,
            "pods": pods,
        },
        {
            "target": "inventory-db",
            "kind": "StatefulSet",
            "namespace": "shop",
            "spec": {"image": "postgres:16", "replicas": 1},
            "pods": [_pod("inventory-db-0", age="41d")],
        },
    ]


def _deploy_5xx(applied: Applied, recovered: bool) -> list[dict[str, Any]]:
    version = "v3.7.4" if recovered else "v3.8.0"
    replica_set = "orders-api-5b8d" if recovered else "orders-api-7c9f"
    return [
        {
            "target": "orders-api",
            "kind": "Deployment",
            "namespace": "shop",
            "spec": {"image": f"orders-api:{version}", "replicas": 6, "strategy": "RollingUpdate"},
            "pods": [
                _pod(f"{replica_set}-{s}", age="10m" if recovered else "14m", version=version)
                for s in ["a4", "b7", "c2", "d9", "e1", "f5"]
            ],
        },
        {
            "target": "orders-db",
            "kind": "StatefulSet",
            "namespace": "shop",
            "spec": {"image": "postgres:16", "replicas": 2},
            "pods": [
                _pod("orders-db-0", age="63d", notes="primary"),
                _pod("orders-db-1", age="63d", notes="replica"),
            ],
        },
    ]


def _crashloop(applied: Applied, recovered: bool) -> list[dict[str, Any]]:
    limit_action = _first(applied, "set_memory_limit")
    limit = limit_action.memory_limit if limit_action and limit_action.memory_limit else "1Gi"
    if recovered:
        pods = [_pod(f"recommendation-svc-84b5-{s}", age="9m", version="v1.18.0") for s in ["q8rt", "w3np", "j6ks"]]
    else:
        oom = "Terminated: reason OOMKilled, exit code 137"
        pods = [
            _pod(
                "recommendation-svc-7d9c-f4hx",
                status="CrashLoopBackOff",
                ready="0/1",
                restarts=7,
                age="24m",
                version="v1.18.0",
                last_state=oom,
            ),
            _pod(
                "recommendation-svc-7d9c-l2bn",
                status="CrashLoopBackOff",
                ready="0/1",
                restarts=6,
                age="21m",
                version="v1.18.0",
                last_state=oom,
            ),
            _pod(
                "recommendation-svc-7d9c-v8ma",
                age="3d",
                version="v1.18.0",
                notes="has not restarted since the index pointer moved: still serving index v6",
            ),
        ]
    return [
        {
            "target": "recommendation-svc",
            "kind": "Deployment",
            "namespace": "discovery",
            "spec": {
                "image": "recommendation-svc:v1.18.0",
                "replicas": 3,
                "resources": {"memory_request": "768Mi", "memory_limit": limit, "cpu_limit": "1000m"},
            },
            "pods": pods,
        },
        {
            "target": "feature-store",
            "kind": "Deployment",
            "namespace": "ml",
            "spec": {"image": "feature-store:v0.31.2", "replicas": 3},
            "pods": [_pod(f"feature-store-55d-{s}", age="8d") for s in ["a", "b", "c"]],
        },
    ]


def _airflow_dag(applied: Applied, recovered: bool) -> list[dict[str, Any]]:
    if recovered:
        age, notes = "10m", "started with secret version 15"
    else:
        age, notes = "2d3h", "started with secret version 14 (current secret version is 15)"
    return [
        {
            "target": "airflow-worker",
            "kind": "Deployment",
            "namespace": "data",
            "spec": {
                "image": "airflow-worker:v2.9.3-w4",
                "replicas": 3,
                "env_from_secret": "warehouse-credentials (injected as env vars, read once at pod start)",
            },
            "pods": [
                _pod(f"airflow-worker-58c7d-{s}", age=age, version="v2.9.3-w4", notes=notes)
                for s in ["k7mz", "t2vq", "b9xw"]
            ],
        },
        {
            "target": "warehouse-proxy",
            "kind": "Deployment",
            "namespace": "data",
            "spec": {
                "image": "warehouse-proxy:v1.4.0",
                "replicas": 2,
                "secret_mount": "warehouse-credentials (file mount, hot reloaded)",
            },
            "pods": [_pod(f"warehouse-proxy-7b6-{s}", age="12d") for s in ["a1", "a2"]],
        },
        {
            "target": "airflow-scheduler",
            "kind": "Deployment",
            "namespace": "data",
            "spec": {"image": "airflow-scheduler:v2.9.3", "replicas": 1},
            "pods": [_pod("airflow-scheduler-6f4-zz", age="21h")],
        },
    ]


def _disk_pressure(applied: Applied, recovered: bool) -> list[dict[str, Any]]:
    pruned = _first(applied, "prune_logs", "node-7") is not None
    level = _first(applied, "set_log_level", "payments-gateway")
    quiet = level is not None and (level.log_level or "").lower() != "debug"
    if pruned:
        conditions = ["Ready=True", "DiskPressure=False"]
        storage = ["0.4 GiB", "0.3 GiB"]
    else:
        conditions = ["Ready=True", "DiskPressure=True (kubelet has disk pressure)"]
        storage = ["21.3 GiB", "16.9 GiB"]
    return [
        {
            "target": "node-7",
            "kind": "Node",
            "spec": {
                "pool": "general-b",
                "ephemeral_storage": "100Gi",
                "kubelet_eviction_threshold": "nodefs.available<10%",
            },
            "conditions": conditions,
            "pods": [
                _pod("payments-gateway-5f7b-n7aa", age="6d", notes=f"ephemeral storage {storage[0]} (container logs)"),
                _pod("payments-gateway-5f7b-n7bb", age="6d", notes=f"ephemeral storage {storage[1]} (container logs)"),
                _pod("search-indexer-66c-n7cc", age="3h", notes="ephemeral storage 1.2 GiB (emptyDir)"),
                _pod("edge-proxy-ds-n7", age="30d", notes="ephemeral storage 0.2 GiB"),
            ],
        },
        {
            "target": "payments-gateway",
            "kind": "Deployment",
            "namespace": "shop",
            "spec": {
                "image": "payments-gateway:v4.6.1",
                "replicas": 4,
                "log_level": "INFO" if quiet else "DEBUG (set by cfg-8841)",
            },
            "pods": [
                _pod(f"payments-gateway-5f7b-{s}", age="6d", node="node-7" if s.startswith("n7") else "node-3")
                for s in ["n7aa", "n7bb", "n3cc", "n3dd"]
            ],
        },
    ]


K8S_STATE: dict[str, K8sBuilder] = {
    "checkout-latency": _checkout_latency,
    "deploy-5xx": _deploy_5xx,
    "crashloop": _crashloop,
    "airflow-dag": _airflow_dag,
    "disk-pressure": _disk_pressure,
}
