#!/usr/bin/env python3
"""F5: sample per-container CPU and memory of the rahbar pods on a kind node.

kind ships without metrics-server, so `kubectl top` is unavailable. This reads the
same container cgroup statistics through `crictl stats` on the kind node container.

    python scripts/sample_resources.py --seconds 1800 --interval 20 \
        --output docs/evidence/a3/F5_resource_samples.json

On minikube (metrics-server addon) use `kubectl top pod -n rahbar --containers`.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import time
from pathlib import Path
from typing import Any


def _crictl(node: str, *args: str) -> Any:
    out = subprocess.run(
        ["docker", "exec", node, "crictl", *args, "-o", "json"],
        check=True, capture_output=True, text=True,
    ).stdout
    return json.loads(out)


def sample(node: str, namespace: str) -> dict[str, dict[str, float]]:
    pods = {p["id"]: p["metadata"]["name"] for p in _crictl(node, "pods", "--namespace", namespace)["items"]}
    containers = {
        c["id"]: (pods.get(c["podSandboxId"], "?"), c["metadata"]["name"])
        for c in _crictl(node, "ps")["containers"]  # running containers only
        if c["podSandboxId"] in pods
    }
    stats = _crictl(node, "stats", "-a")["stats"]
    result: dict[str, dict[str, float]] = {}
    for st in stats:
        cid = st["attributes"]["id"]
        if cid not in containers:
            continue
        pod, name = containers[cid]
        cpu_nano = float(st.get("cpu", {}).get("usageNanoCores", {}).get("value", 0))
        mem = float(st.get("memory", {}).get("workingSetBytes", {}).get("value", 0))
        result[f"{pod}/{name}"] = {"cpu_millicores": round(cpu_nano / 1e6, 1), "mem_mib": round(mem / 2**20, 1)}
    return result


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--node", default="rahbar-cluster-control-plane")
    ap.add_argument("--namespace", default="rahbar")
    ap.add_argument("--seconds", type=int, default=600)
    ap.add_argument("--interval", type=int, default=20)
    ap.add_argument("--output", type=Path, required=True)
    args = ap.parse_args()

    samples: list[dict[str, Any]] = []
    end = time.time() + args.seconds
    while time.time() < end:
        try:
            samples.append({"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "pods": sample(args.node, args.namespace)})
        except (subprocess.CalledProcessError, json.JSONDecodeError, KeyError) as exc:
            samples.append({"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "error": str(exc)})
        time.sleep(args.interval)

    # Summarise per workload (strip the pod hash so replicas aggregate)
    summary: dict[str, dict[str, float]] = {}
    for s in samples:
        for key, v in s.get("pods", {}).items():
            pod, name = key.split("/")
            parts = pod.split("-")
            workload = "-".join(parts[:-2]) if len(parts) > 2 and parts[0] in {"api", "redis", "ui"} else (
                "-".join(parts[:-1]) if len(parts) > 1 and not pod.startswith("chroma") else pod)
            w = summary.setdefault(f"{workload}/{name}", {"samples": 0, "cpu_m_max": 0.0, "cpu_m_sum": 0.0, "mem_mib_max": 0.0})
            w["samples"] += 1
            w["cpu_m_sum"] += v["cpu_millicores"]
            w["cpu_m_max"] = max(w["cpu_m_max"], v["cpu_millicores"])
            w["mem_mib_max"] = max(w["mem_mib_max"], v["mem_mib"])
    for w in summary.values():
        w["cpu_m_mean"] = round(w.pop("cpu_m_sum") / w["samples"], 1)

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps({"summary": summary, "samples": samples}, indent=2), encoding="utf-8")
    print(f"{'workload/container':<40} {'n':>3} {'cpu mean m':>10} {'cpu max m':>10} {'mem max MiB':>11}")
    for k, w in sorted(summary.items()):
        print(f"{k:<40} {w['samples']:>3} {w['cpu_m_mean']:>10} {w['cpu_m_max']:>10} {w['mem_mib_max']:>11}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
