#!/usr/bin/env python3
"""GSB two-job / one-floating-seat drill web app.

Sits between the browser and the licence service + per-job workers:

* the seat itself is owned by the licence service (single source of truth),
* each submitted job gets its own worker process that acquires the lease,
  runs the sample job, renews the lease, and reports back here,
* the web app shows lease window, seat holder and run results,
* two drill actions are exposed: submit a sample job, and make the licence
  service answer the next renewal late.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import requests
from flask import Flask, jsonify, render_template, request

BASE = Path(__file__).resolve().parent
WORKER = str(BASE / "worker.py")
JOBS_DIR = Path(os.environ.get("JOBS_DIR", str(BASE.parent / "jobs")))
LICENSE_URL = os.environ.get("LICENSE_URL", "http://license:5001").rstrip("/")
PORT = int(os.environ.get("PORT", "5000"))

app = Flask(__name__)


# ---------------------------------------------------------------------------
# Job registry (persisted on disk so a web restart does not lose the drill)
# ---------------------------------------------------------------------------
class Registry:
    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.RLock()
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            self.write({"seq": 0, "jobs": []})

    def read(self) -> dict:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"seq": 0, "jobs": []}

    def write(self, data: dict) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    def mutate(self, fn):
        with self.lock:
            data = self.read()
            result = fn(data)
            self.write(data)
            return result

    def snapshot(self) -> dict:
        with self.lock:
            return self.read()


registry = Registry(Path(os.environ.get("REGISTRY_FILE", "/tmp/gsb-registry.json")))


def license_request(path: str, method="GET", body=None, timeout=10.0):
    try:
        resp = requests.request(method, f"{LICENSE_URL}{path}", json=body, timeout=timeout)
        return resp.status_code, resp.json()
    except requests.RequestException as exc:
        return None, {"error": str(exc)}


def worker_alive(pid: int | None) -> bool:
    """True if pid exists and is not a zombie."""
    if not pid:
        return False
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return stat.rsplit(")", 1)[-1].strip().split()[0] not in ("Z", "X")


def live_state(run_id: str) -> dict:
    try:
        return json.loads((JOBS_DIR / run_id / "live.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def job_view(job: dict) -> dict:
    live = live_state(job["run_id"])
    live["worker_alive"] = worker_alive(live.get("worker_pid") or job.get("worker_pid"))
    live["run_id"] = job["run_id"]
    live["label"] = job.get("label")
    live["exit_after"] = job.get("exit_after")
    live["linger"] = job.get("linger")
    live["created_at"] = job.get("created_at")
    if not live.get("phase"):
        live["phase"] = job.get("phase")
    # A live file can be missing (worker crashed before writing) or stale (web
    # container restarted).  Always expose a usable summary without pretending
    # the job is already finished while its worker is still starting up.
    if not live.get("phase"):
        pid = job.get("worker_pid")
        if pid and worker_alive(pid):
            live["phase"] = "starting"
        else:
            live["phase"] = "finished"
            live["result"] = live.get("result") or "unknown"
            live["note"] = "worker state file missing or unreadable"
    return live


def running_workers() -> list[tuple[str, int]]:
    """Jobs whose worker process is still alive (used after a web restart)."""
    out = []
    for job in registry.snapshot()["jobs"]:
        live = live_state(job["run_id"])
        pid = live.get("worker_pid") or job.get("worker_pid")
        if pid and worker_alive(pid):
            out.append((job["run_id"], int(pid)))
    return out


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@app.get("/")
def index():
    return render_template("index.html")


@app.get("/api/state")
def api_state():
    code, lic = license_request("/state", timeout=5)
    jobs = [job_view(j) for j in registry.snapshot()["jobs"]]
    return jsonify({
        "license": {
            "reachable": code == 200,
            "lease_seconds": lic.get("lease_seconds"),
            "server_time": lic.get("server_time"),
            "seat": lic.get("seat"),
            "delay": lic.get("delay", {"seconds": 0, "remaining": 0}),
            "history": lic.get("history", []),
        },
        "jobs": jobs,
        "now": time.time(),
    })


@app.post("/api/jobs")
def submit_job():
    payload = request.get_json(silent=True) or {}
    try:
        exit_after = float(payload.get("exit_after", 6))
        linger = float(payload.get("linger", 6))
    except (TypeError, ValueError):
        return jsonify({"error": "exit_after/linger must be numeric"}), 400
    if not (0 <= exit_after <= 120 and 0 <= linger <= 120):
        return jsonify({"error": "exit_after/linger must be between 0 and 120"}), 400
    label = str(payload.get("label") or "sample job").strip()[:40]
    run_id = f"{time.strftime('%H%M%S')}-{os.urandom(2).hex()}"

    def add(data):
        data["seq"] += 1
        data["jobs"].insert(0, {"run_id": run_id, "label": label,
                                "exit_after": exit_after, "linger": linger,
                                "created_at": time.time(),
                                "phase": "waiting_seat"})
    registry.mutate(add)
    work = JOBS_DIR / run_id
    work.mkdir(parents=True, exist_ok=True)
    (work / "config.json").write_text(json.dumps(
        {"exit_after": exit_after, "linger": linger}), encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, WORKER, "--run-id", run_id,
         "--license", LICENSE_URL, "--jobs", str(JOBS_DIR)],
        start_new_session=True, close_fds=True, cwd=str(BASE),
        stdout=open(work / "worker.log", "ab"), stderr=subprocess.STDOUT,
    )
    registry.mutate(lambda d: [j.update({"worker_pid": proc.pid})
                               for j in d["jobs"] if j["run_id"] == run_id])
    return jsonify({"ok": True, "run_id": run_id}), 201


@app.post("/api/jobs/<run_id>/stop")
def stop_job(run_id: str):
    matches = [j for j in registry.snapshot()["jobs"] if j["run_id"] == run_id]
    if not matches:
        return jsonify({"error": "unknown job"}), 404
    work = JOBS_DIR / run_id
    (work / "STOP").write_text("stop requested by operator\n", encoding="utf-8")
    return jsonify({"ok": True}), 202


@app.post("/api/jobs/<run_id>/release")
def release_when_gone(run_id: str):
    """Manual release, only accepted after the web app sees every PID dead."""
    jobs = [j for j in registry.snapshot()["jobs"] if j["run_id"] == run_id]
    if not jobs:
        return jsonify({"error": "unknown job"}), 404
    live = live_state(run_id)
    pids = [p for p in (live.get("main_pid"), live.get("child_pid")) if p]
    alive = [p for p in pids if worker_alive(p)]
    if alive:
        return jsonify({"error": "job processes are still alive",
                        "live_pids": alive}), 409
    code, body = license_request(f"/lease/{live.get('lease_id')}/release", "POST",
                                 {"processes_gone": True, "pids_checked": pids,
                                  "verified_at": time.time(), "reason": "manual"},
                                 timeout=10)
    return jsonify(body), (code or 503)


@app.post("/api/delay")
def arm_delay():
    payload = request.get_json(silent=True) or {}
    code, body = license_request("/admin/delay_renewal", "POST", payload, timeout=10)
    if code is None:
        return jsonify(body), 503
    return jsonify(body), code


@app.post("/api/reset")
def reset():
    # Refuse to wipe out jobs whose real processes are still alive: that would
    # leave untracked processes and an unreleasable lease.
    alive = running_workers()
    alive_jobs = [r for r, _ in alive]
    if alive_jobs:
        return jsonify({"error": "workers still running; stop them first",
                        "live_workers": alive_jobs}), 409
    registry.mutate(lambda d: d.update({"seq": 0, "jobs": []}))
    code, body = license_request("/admin/reset", "POST", {}, timeout=10)
    if code is None:
        return jsonify(body), 503
    return jsonify(body), code


@app.post("/api/reconcile")
def reconcile():
    """After a web restart: re-check workers that are still alive.

    A worker keeps running independently of the web container, so it is safe
    to simply report them; a worker whose PID is gone while its lease is still
    held is surfaced for an explicit release (never released blindly).

    Returns a list of live workers and any stuck leases.
    """
    live_workers = running_workers()
    code, lic = license_request("/state", timeout=5)
    seat = (lic or {}).get("seat")
    return jsonify({
        "live_workers": [{"run_id": r, "pid": p} for r, p in live_workers],
        "seat": seat,
        "needs_release": bool(seat) and not any(r == seat.get("run_id")
                                               for r, _ in live_workers),
    })


@app.get("/api/jobs/<run_id>/detail")
def job_detail(run_id: str):
    jobs = [j for j in registry.snapshot()["jobs"] if j["run_id"] == run_id]
    if not jobs:
        return jsonify({"error": "unknown job"}), 404
    view = job_view(jobs[0])
    view["events"] = view.get("events", [])[-80:]
    return jsonify(view)


@app.get("/healthz")
def healthz():
    return jsonify({"ok": True})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT, threaded=True, debug=False, use_reloader=False)
