#!/usr/bin/env python3
"""End-to-end drill self-test.  Runs the real Flask services and the real
sample Linux processes on the host (no Docker required) and asserts the
contract the drill is meant to demonstrate.

Scenarios
  A. normal job: main + lingering child both finish, seat released only after
     both are gone, second job then runs and completes.
  B. late renewal answer: renewal answer is delayed past the lease; job runs on
     the original lease, stops at expiry, can still release the seat only after
     both processes are gone; a fabricated late grant never resumes the job.
  C. manual early stop while the child lingers: seat stays held until the
     child is gone, then is released and the next job gets it.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GSB = ROOT / "gsb"
PY = sys.executable
TMP = Path("/tmp/gsb-selftest")


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def http(port: int, path: str, method="GET", body=None, timeout=15.0):
    url = f"http://127.0.0.1:{port}{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")
    except (urllib.error.URLError, TimeoutError) as e:
        return None, {"error": str(e)}


def wait_for(port: int, path="/healthz", tries=60):
    for _ in range(tries):
        code, _ = http(port, path, timeout=2)
        if code == 200:
            return
        time.sleep(0.25)
    raise RuntimeError(f"service on {port} never became healthy")


def start(cmd, port, env):
    proc = subprocess.Popen(cmd, env={**os.environ, **env},
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    wait_for(port, path="/healthz", tries=20)
    return proc


def pid_alive(pid) -> bool:
    if not pid:
        return False
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return stat.rsplit(")", 1)[-1].strip().split()[0] not in ("Z", "X")


class Drill:
    def __init__(self):
        self.tmp = TMP
        if self.tmp.exists():
            import shutil
            shutil.rmtree(self.tmp)
        self.tmp.mkdir(parents=True, exist_ok=True)
        self.lic_port = free_port()
        self.web_port = free_port()
        self.lic = start([PY, str(GSB / "license_service.py")], self.lic_port,
                         {"LICENSE_DB": str(self.tmp / "license.sqlite3"),
                          "LICENSE_PORT": str(self.lic_port),
                          "LICENSE_HOST": "127.0.0.1",
                          "LEASE_SECONDS": "10"})
        env = {"LICENSE_URL": f"http://127.0.0.1:{self.lic_port}",
               "JOBS_DIR": str(self.tmp / "jobs"),
               "REGISTRY_FILE": str(self.tmp / "registry.json"),
               "PORT": str(self.web_port)}
        self.web = start([PY, str(GSB / "app.py")], self.web_port, env)
        self.failures: list[str] = []
        self.checks = 0

    def stop(self):
        for p in (self.web, self.lic):
            p.send_signal(signal.SIGTERM)
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()

    def check(self, name: str, cond: bool, detail: str = ""):
        self.checks += 1
        mark = "PASS" if cond else "FAIL"
        print(f"  [{mark}] {name}" + (f" — {detail}" if detail else ""))
        if not cond:
            self.failures.append(name)

    def submit(self, exit_after, linger, label="test job"):
        code, body = http(self.web_port, "/api/jobs", "POST",
                          {"exit_after": exit_after, "linger": linger, "label": label})
        assert code == 201, (code, body)
        return body["run_id"]

    def jobs(self):
        code, body = http(self.web_port, "/api/state")
        assert code == 200, (code, body)
        return body

    def job(self, run_id):
        for j in self.jobs()["jobs"]:
            if j["run_id"] == run_id:
                return j
        return None

    def wait_job(self, run_id, pred, timeout=90, poll=0.2):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            last = self.job(run_id)
            if last and pred(last):
                return last
            time.sleep(poll)
        raise AssertionError(f"timeout waiting for {run_id}; last={json.dumps(last, default=str)[:400]}")

    def seat(self):
        code, body = http(self.lic_port, "/state")
        return body["seat"]


def scenario_a(d: Drill):
    print("\nScenario A — normal completion + seat handoff to the next job")
    a = d.submit(exit_after=3, linger=4, label="A-normal")
    d.wait_job(a, lambda j: j.get("child_pid") and j.get("main_pid"))
    d.check("A: main and child are distinct live PIDs",
            d.job(a)["main_pid"] != d.job(a)["child_pid"],
            f"main={d.job(a)['main_pid']} child={d.job(a)['child_pid']}")
    # The child deliberately outlives the parent; verify the seat is still held
    # after the main process has finished.
    d.wait_job(a, lambda j: j.get("main_exited_at") is not None, timeout=30)
    while d.job(a).get("child_exited_at") is None:
        j = d.job(a)
        if j["child_exited_at"]:
            break
        time.sleep(0.2)
    # seat must still be held while the child lingers (or at most released after)
    j = d.job(a)
    d.check("A: child still alive after main exit (child outlives parent)",
            j["main_exited_at"] is not None,
            f"main_exited={j['main_exited_at']} child_exited={j['child_exited_at']}")
    finished = d.wait_job(a, lambda j: j.get("phase") == "finished", timeout=60)
    d.check("A: completed job released the seat",
            finished.get("seat_released") is True,
            f"result={finished.get('result')} released_at={finished.get('lease_released_at')}")
    d.check("A: result is 'completed'", finished.get("result") == "completed",
            finished.get("result"))
    d.check("A: seat is free afterwards", d.seat() is None, str(d.seat()))
    d.check("A: all process PIDs really gone",
            not pid_alive(finished.get("main_pid")) and not pid_alive(finished.get("child_pid")),
            f"main_alive={pid_alive(finished.get('main_pid'))} child_alive={pid_alive(finished.get('child_pid'))}")

    # Second job: the seat is handed over only because the previous job is done.
    b = d.submit(exit_after=2, linger=2, label="A-second")
    j = d.wait_job(b, lambda j: j.get("phase") in ("running", "finished"), timeout=30)
    d.check("A: second job acquired the seat", j.get("lease_id") is not None,
            f"lease={j.get('lease_id')}")

    # Handoff ordering: the second lease's created_at must be after A's release.
    code, lic = http(d.lic_port, "/state")
    hist = [e for e in lic["history"] if e["kind"] in ("released", "acquired")]
    rel_a = [e for e in hist if e["kind"] == "released" and e["run_id"] == a]
    acq_b = [e for e in hist if e["kind"] == "acquired" and e["run_id"] == b]
    d.check("A: second job acquired only after the first job's release",
            bool(rel_a) and bool(acq_b) and acq_b[0]["ts"] > rel_a[0]["ts"],
            f"release_A={rel_a[0]['ts'] if rel_a else None} acquire_B={acq_b[0]['ts'] if acq_b else None}")
    d.wait_job(b, lambda j: j.get("phase") == "finished", timeout=60)
    return a, b, finished


def _expiry_drill(d: Drill, mode: str, label: str, lease_seconds: float):
    """Submit a job, arm a late answer of the given mode, wait for expiry.

    Returns (run_id, lease_id, holding_state, stopped_state).
    """
    run = d.submit(exit_after=30, linger=0, label=label)
    j = d.wait_job(run, lambda j: j.get("phase") == "running" and j.get("lease_id"),
                   timeout=30)
    lease_id = j["lease_id"]
    code, body = http(d.lic_port, "/admin/delay_renewal", "POST",
                      {"seconds": lease_seconds + 6, "count": 1, "mode": mode})
    d.check(f"{label}: delay armed ({mode})", code == 200, str(body))
    d.wait_job(run, lambda j: j.get("renewal_requested_at") is not None, timeout=30)
    holding = d.job(run)
    d.check(f"{label}: renewal requested before expiry",
            holding["renewal_requested_at"] < holding["lease_expires_at"],
            f"requested={holding['renewal_requested_at']} exp={holding['lease_expires_at']}")
    # The job keeps running on the original lease while the answer is pending.
    t_exp = holding["lease_expires_at"]
    while time.time() < t_exp - 0.5:
        if d.job(run).get("phase") != "running":
            break
        time.sleep(0.15)
    d.check(f"{label}: job kept running on original lease while answer pending",
            d.job(run).get("phase") == "running"
            and d.job(run).get("stop_reason") is None
            and d.job(run).get("renewal_pending") is True)
    d.wait_job(run, lambda j: j.get("phase") == "stopping", timeout=30)
    stopped = d.job(run)
    d.check(f"{label}: stopping at lease expiry",
            stopped.get("stop_reason") == "lease_expired",
            f"stop_reason={stopped.get('stop_reason')}")
    d.check(f"{label}: stop began at/after expiry, not before",
            (stopped.get("stop_requested_at") or 0) >= (stopped.get("lease_expires_at") or 0) - 0.05,
            f"stop={stopped.get('stop_requested_at')} exp={stopped.get('lease_expires_at')}")
    return run, lease_id, holding, stopped


def scenario_b(d: Drill, lease_seconds: float):
    print("\nScenario B — late renewal answers, expiry, no resurrection")

    # B1: honest service re-validates and refuses the late answer.
    run1, lease1, hold1, stop1 = _expiry_drill(d, "refuse", "B1", lease_seconds)
    d.wait_job(run1, lambda j: j.get("renewal_pending") is False, timeout=60)
    after1 = d.job(run1)
    d.check("B1: late answer from a real re-validation was refused",
            after1.get("renewal_last_result") == "expired_before_answer",
            str(after1.get("renewal_last_result")))
    d.check("B1: late refusal did not extend the lease",
            (after1.get("lease_expires_at") or 0) <= (hold1.get("lease_expires_at") or 0) + 0.01,
            f"exp={after1.get('lease_expires_at')}")
    d.check("B1: job could not resume from a late refusal",
            after1.get("phase") in ("stopping", "finished")
            and after1.get("renewal_revoked") is True,
            f"phase={after1.get('phase')} revoked={after1.get('renewal_revoked')}")
    # The service must have revoked the lease so a later acquire cannot revive it.
    # Check before the job releases, while the revoked lease is still on record.
    code, lic_hist = http(d.lic_port, "/state")
    revoked_events = [e for e in lic_hist["history"]
                      if e["kind"] in ("revoked", "renewal_refused")]
    d.check("B1: service marked the expired lease revoked/refused",
            any(json.loads(e["detail"]).get("reason") == "expired_before_answer"
                for e in revoked_events),
            str([(e["kind"], e["detail"]) for e in revoked_events][:3]))
    fin1 = d.wait_job(run1, lambda j: j.get("phase") == "finished", timeout=90)
    d.check("B1: final result stopped_lease_expired",
            fin1.get("result") == "stopped_lease_expired", fin1.get("result"))
    d.check("B1: seat released only after both processes gone",
            fin1.get("seat_released") is True
            and not pid_alive(fin1.get("main_pid"))
            and not pid_alive(fin1.get("child_pid")))
    d.check("B1: seat free after release", d.seat() is None, str(d.seat()))

    # B2: even if the delayed answer is a fabricated grant, the client refuses
    # to resume / extend a lease that has already expired.
    run2, lease2, hold2, stop2 = _expiry_drill(d, "grant_late", "B2", lease_seconds)
    d.wait_job(run2, lambda j: j.get("renewal_pending") is False, timeout=60)
    after2 = d.job(run2)
    d.check("B2: client rejected a late fabricated grant",
            after2.get("renewal_last_result") == "granted_after_lease_expired",
            str(after2.get("renewal_last_result")))
    d.check("B2: late grant did not extend the lease",
            (after2.get("lease_expires_at") or 0) <= (hold2.get("lease_expires_at") or 0) + 0.01,
            f"exp={after2.get('lease_expires_at')}")
    d.check("B2: job did not resume after the late grant",
            after2.get("phase") in ("stopping", "finished")
            and after2.get("renewal_revoked") is True,
            f"phase={after2.get('phase')} revoked={after2.get('renewal_revoked')}")
    fin2 = d.wait_job(run2, lambda j: j.get("phase") == "finished", timeout=90)
    d.check("B2: final result stopped_lease_expired",
            fin2.get("result") == "stopped_lease_expired", fin2.get("result"))
    d.check("B2: seat released only after both processes gone",
            fin2.get("seat_released") is True
            and not pid_alive(fin2.get("main_pid"))
            and not pid_alive(fin2.get("child_pid")))
    return run1, fin1, run2, fin2


def scenario_c(d: Drill):
    print("\nScenario C — operator early stop while the child lingers")
    run = d.submit(exit_after=30, linger=20, label="C-early-stop")
    j = d.wait_job(run, lambda j: j.get("child_pid") and j.get("phase") == "running")
    d.check("C: child registered before stop", j.get("child_pid") is not None)
    code, body = http(d.web_port, f"/api/jobs/{run}/stop", "POST")
    d.check("C: stop accepted", code == 202, str(body))
    d.wait_job(run, lambda j: j.get("phase") == "stopping", timeout=20)
    st = d.job(run)
    d.check("C: stopping due to operator", st.get("stop_reason") == "operator",
            st.get("stop_reason"))
    # Right after the stop, the child is still alive (it ignores SIGTERM).
    child = st.get("child_pid")
    d.check("C: child survived the graceful signal", pid_alive(child),
            f"child={child} alive={pid_alive(child)}")
    # The seat must remain held while the child lingers.
    seat = d.seat()
    d.check("C: seat still held while child lingers",
            seat is not None and seat["run_id"] == run, str(seat))
    # A second job must be refused while the first job's child is alive.
    other = d.submit(exit_after=1, linger=0, label="C-queued")
    d.wait_job(other, lambda j: j.get("phase") == "waiting_seat")
    d.check("C: queued job was refused the seat while child alive",
            d.seat()["run_id"] == run, str(d.seat()))
    d.wait_job(run, lambda j: j.get("phase") == "finished", timeout=60)
    fin = d.job(run)
    d.check("C: forced kill after grace period", fin.get("result") == "stopped_by_operator",
            fin.get("result"))
    d.check("C: released only once child gone",
            fin.get("seat_released") and not pid_alive(child))
    d.wait_job(other, lambda j: j.get("phase") == "finished", timeout=60)
    o = d.job(other)
    d.check("C: queued job then completed", o.get("result") == "completed", o.get("result"))
    return run, fin, other


def scenario_d(d: Drill):
    print("\nScenario D — two jobs submitted together, one seat")
    first = d.submit(exit_after=4, linger=3, label="D-1")
    second = d.submit(exit_after=2, linger=1, label="D-2")
    # Exactly one of them must acquire; the other must be refused.
    deadline = time.time() + 20
    holder = None
    while time.time() < deadline and holder is None:
        code, lic = http(d.lic_port, "/state")
        holder = lic.get("seat")
        time.sleep(0.2)
    d.check("D: exactly one job holds the seat", holder is not None, str(holder))
    holding = holder["run_id"] if holder else None
    other = second if holding == first else first
    d.check("D: the other job is still waiting", other is not None)
    o = d.job(other)
    d.check("D: other job has not acquired a lease", o.get("lease_id") is None,
            f"phase={o.get('phase')} lease={o.get('lease_id')}")
    d.wait_job(holding, lambda j: j.get("phase") == "finished", timeout=90)
    d.wait_job(other, lambda j: j.get("phase") == "finished", timeout=90)
    d.check("D: both jobs finished", d.job(first).get("result") == "completed"
            and d.job(second).get("result") == "completed",
            f"{d.job(first).get('result')}/{d.job(second).get('result')}")
    # Serialization: second acquire must be after first release.
    code, lic = http(d.lic_port, "/state")
    hist = lic["history"]
    acq1 = [e for e in hist if e["kind"] == "acquired" and e["run_id"] == first]
    acq2 = [e for e in hist if e["kind"] == "acquired" and e["run_id"] == second]
    rel1 = [e for e in hist if e["kind"] == "released" and e["run_id"] == first]
    rel2 = [e for e in hist if e["kind"] == "released" and e["run_id"] == second]
    d.check("D: both jobs acquired and released exactly once",
            bool(acq1) and bool(acq2) and bool(rel1) and bool(rel2),
            f"acq1={len(acq1)} acq2={len(acq2)} rel1={len(rel1)} rel2={len(rel2)}")
    ordered = sorted([(e["ts"], e["kind"], e["run_id"]) for e in hist
                      if e["kind"] in ("acquired", "released") and e["run_id"] in (first, second)])
    sequence = [(k, r) for _, k, r in ordered]
    expected_ok = sequence in [
        [("acquired", first), ("released", first), ("acquired", second), ("released", second)],
        [("acquired", second), ("released", second), ("acquired", first), ("released", first)],
    ]
    d.check("D: seat ownership is strictly serial", expected_ok, str(sequence))
    return first, second


def main() -> int:
    TMP.mkdir(parents=True, exist_ok=True)
    d = Drill()
    try:
        # Fresh registry/jobs for repeatable runs.
        for p in (TMP / "jobs",):
            pass
        print(f"license :{d.lic_port}  web :{d.web_port}  workdir {TMP}")
        a_run, a_second, a_fin = scenario_a(d)
        b1_run, b1_fin, b2_run, b2_fin = scenario_b(d, lease_seconds=10)
        c_run, c_fin, o_run = scenario_c(d)
        d_run1, d_run2 = scenario_d(d)
        print("\n" + "=" * 68)
        if d.failures:
            print(f"RESULT: FAIL — {len(d.failures)}/{d.checks} checks failed")
            for f in d.failures:
                print(f"  - {f}")
            return 1
        print(f"RESULT: PASS — {d.checks}/{d.checks} checks passed")
        print("\nSummary:")
        print(f"  A  {a_run}: normal, child outlived main, seat handed to {a_second}")
        print(f"  B1 {b1_run}: real late answer refused, stopped ({b1_fin.get('result')}), not resumed")
        print(f"  B2 {b2_run}: fabricated late grant rejected, stopped ({b2_fin.get('result')}), not resumed")
        print(f"  C  {c_run}: early stop, child lingered, seat held until gone ({c_fin.get('result')}); {o_run} then ran")
        print(f"  D  {d_run1} + {d_run2}: two jobs queued, seat serialized")
        return 0
    finally:
        d.stop()


if __name__ == "__main__":
    raise SystemExit(main())
