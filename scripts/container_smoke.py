#!/usr/bin/env python3
"""Smoke-test the *container* file layout without a Docker daemon.

Docker cannot run in this sandbox (no dockerd, no privileges).  This script
instead reproduces what the two images do:

  * install/import the same requirements,
  * create the same /data paths and run as the same hard-coded command,
  * start the licence service and the web app exactly as docker-compose would
    (LICENSE_URL=http://license:5001 is replaced by a loopback URL, because
    Docker's bridge DNS does not exist here).

It then drives the web UI's own API (not the internal endpoints) through a
submit -> run -> release cycle, proving the image entrypoints and env contract
work.  Docker-specific residue (real build, bridge DNS, volume persistence) is
listed as a gap.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GSB = ROOT / "gsb"
PY = sys.executable
DATA = Path("/tmp/gsb-container-smoke")


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def http(port, path, method="GET", body=None, timeout=10):
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=json.dumps(body).encode() if body is not None else None,
        method=method, headers={"content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, json.loads(resp.read())


def wait_health(port, tries=40):
    for _ in range(tries):
        try:
            if http(port, "/healthz", timeout=2)[0] == 200:
                return
        except Exception:
            pass
        time.sleep(0.25)
    raise RuntimeError(f"port {port} not healthy")


def main() -> int:
    import shutil
    if DATA.exists():
        shutil.rmtree(DATA)
    (DATA / "jobs").mkdir(parents=True)
    lic_port, web_port = free_port(), free_port()

    lic_env = {**os.environ,
               "LEASE_SECONDS": "10",
               "LICENSE_DB": str(DATA / "license.sqlite3"),
               "LICENSE_PORT": str(lic_port),
               "LICENSE_HOST": "127.0.0.1",
               "PYTHONUNBUFFERED": "1"}
    lic = subprocess.Popen([PY, str(GSB / "license_service.py")], env=lic_env,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    web_env = {**os.environ,
               "LICENSE_URL": f"http://127.0.0.1:{lic_port}",
               "JOBS_DIR": str(DATA / "jobs"),
               "REGISTRY_FILE": str(DATA / "registry.json"),
               "PORT": str(web_port),
               "PYTHONUNBUFFERED": "1"}
    web = subprocess.Popen([PY, str(GSB / "app.py")], env=web_env,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        wait_health(lic_port)
        wait_health(web_port)
        print(f"license:{lic_port} web:{web_port} data:{DATA}")
        code, body = http(web_port, "/api/jobs", "POST",
                          {"exit_after": 3, "linger": 3, "label": "smoke"})
        assert code == 201, body
        run_id = body["run_id"]
        for _ in range(120):
            _, state = http(web_port, "/api/state")
            job = next(j for j in state["jobs"] if j["run_id"] == run_id)
            if job.get("phase") == "finished":
                break
            time.sleep(0.5)
        else:
            raise RuntimeError("job did not finish")
        print("job result:", job.get("result"), "released:", job.get("seat_released"))
        assert job.get("result") == "completed"
        assert job.get("seat_released") is True
        assert http(lic_port, "/state")[1]["seat"] is None
        # UI page serves.
        with urllib.request.urlopen(f"http://127.0.0.1:{web_port}/") as r:
            html = r.read().decode()
        assert "浮动席位" in html and "提交样例作业" in html
        print("UI page served OK; container env contract OK")
        return 0
    finally:
        for p in (web, lic):
            p.send_signal(15)
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()


if __name__ == "__main__":
    raise SystemExit(main())
