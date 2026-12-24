"""Fail if the API tests' stack runs a Ray process or listens on a port that isn't ours.

Run by the api-tests-queue-backend job once its suite has passed (#1602): with
``INDEXING_BACKEND=queue`` the API and the queue worker each listen on one port,
so any other one, whatever its number, is a server nobody meant to start.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

COMPOSE_FILE = Path(__file__).resolve().parents[1] / "docker-compose.yaml"
#: Each service: a word of its own command line, so an empty process list isn't a pass, and the ports it listens on.
SERVICES = {
    "openrag": ("uvicorn", {8080}),
    "indexing-worker-cpu": ("di.indexing_worker", {9464}),
}
_RAY_PROCESS = re.compile(r"raylet|gcs_server|ray::|/ray/")
_LISTEN = "0A"
#: Docker's own DNS resolver, 127.0.0.11, as ``/proc/net/tcp`` writes it.
_DOCKER_DNS = "0B00007F"


def ray_processes(top: str) -> list[str]:
    """The lines of ``docker compose top`` that are a Ray process."""
    return [line.strip() for line in top.splitlines() if _RAY_PROCESS.search(line)]


def listening_ports(proc_net_tcp: str) -> set[int]:
    """The ports listened on, from ``/proc/net/tcp`` and ``/proc/net/tcp6``."""
    ports = set()
    for line in proc_net_tcp.splitlines():
        fields = line.split()
        if len(fields) < 4 or fields[3] != _LISTEN:
            continue
        address, _, port = fields[1].rpartition(":")
        if address != _DOCKER_DNS:
            ports.add(int(port, 16))
    return ports


def problems(service: str, top: str, proc_net_tcp: str) -> list[str]:
    command, expected = SERVICES[service]
    found = [f"{service} runs a Ray process: {line}" for line in ray_processes(top)]
    if command not in top:
        found.append(f"{service} doesn't run {command}:\n{top}")
    if (ports := listening_ports(proc_net_tcp)) != expected:
        found.append(f"{service} listens on {sorted(ports)}, not on {sorted(expected)}")
    return found


def _compose(*args: str) -> str:
    command = ["docker", "compose", "-f", str(COMPOSE_FILE), "--profile", "queue", *args]
    return subprocess.run(command, check=True, stdout=subprocess.PIPE, text=True).stdout


def main() -> int:
    found = []
    for service in SERVICES:
        # The second file is missing on a host without IPv6.
        sockets = _compose("exec", "-T", service, "sh", "-c", "cat /proc/net/tcp; cat /proc/net/tcp6 || true")
        found += problems(service, _compose("top", service), sockets)
    print("\n".join(found) or "No Ray process, and no port open but the API's and the worker's /metrics.")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
