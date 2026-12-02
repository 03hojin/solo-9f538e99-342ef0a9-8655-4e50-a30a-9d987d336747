#!/usr/bin/env python3
"""Per-job worker: acquire the floating seat, run the sample job, renew the
lease, stop on expiry, and release the seat only when *every* process of the
job has exited.

The worker never resumes a job after the lease expired, regardless of what a
late renewal answer says.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import requests

BASE = Path(__file__).resolve().parent
SIM = str(BASE / "sim_job.py")
NOMINAL_LEASE = 10.0
STOP_GRACE_SECONDS = float(os.environ.get("STOP_GRACE_SECONDS", "8"))


def now() -> float:
    return time.time()


def pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return stat.rsplit(")", 1)[-1].strip().split()[0] not in ("Z", "X")


def read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


class Worker:
    def __init__(self, run_id: str, app_url: str, license_url: str, jobs_dir: Path):
        self.run_id = run_id
        self.app_url = app_url.rstrip("/")
        self.license_url = license_url.rstrip("/")
        self.work = jobs_dir / run_id
        self.work.mkdir(parents=True, exist_ok=True)
        self.live_path = self.work / "live.json"
        self.stop_path = self.work / "STOP"
        self.lock = threading.RLock()
        self.live: dict = {
            "run_id": run_id,
            "worker_pid": os.getpid(),
            "phase": "waiting_seat",
            "status": "waiting_seat",
            "lease_id": None,
            "lease_seconds": None,
            "lease_expires_at": None,
            "lease_server_expires_at": None,
            "renewal_pending": False,
            "renewal_last_result": None,
            "renewal_requested_at": None,
            "renewal_answered_at": None,
            "clock_offset": 0.0,
            "stop_reason": None,
            "stop_requested_at": None,
            "main_pid": None,
            "child_pid": None,
            "main_started_at": None,
            "main_exited_at": None,
            "child_exited_at": None,
            "all_processes_gone": False,
            "all_gone_at": None,
            "lease_released_at": None,
            "result": None,
            "note": None,
            "events": [],
        }
        self.main_popen: subprocess.Popen | None = None
        self.renew_thread: threading.Thread | None = None
        self.renew_lock = threading.Lock()
        self._renew_threads: list[threading.Thread] = []
        self._write()

    # -- state file for the web app -------------------------------------
    def event(self, kind: str, detail=None) -> None:
        with self.lock:
            self.live["events"].append({"ts": now(), "kind": kind,
                                        "detail": detail or {}})
            self.live["updated_at"] = now()
            self._write()

    def set(self, **fields) -> None:
        with self.lock:
            self.live.update(fields)
            self.live["updated_at"] = now()
            self._write()

    def _write(self) -> None:
        tmp = self.live_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.live, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.live_path)

    def snapshot(self) -> dict:
        with self.lock:
            return json.loads(json.dumps(self.live))

    # -- licence service ------------------------------------------------
    def lic(self, path: str, method="GET", body=None, timeout=10.0):
        try:
            r = requests.request(method, f"{self.license_url}{path}",
                                 json=body, timeout=timeout)
            return r.status_code, r.json()
        except requests.RequestException as exc:
            return None, {"error": str(exc)}

    def server_now(self) -> float | None:
        code, body = self.lic("/state", timeout=5)
        if code == 200 and "server_time" in body:
            return float(body["server_time"])
        return None

    def estimate_clock_offset(self) -> float:
        """Round-trip estimate of service_clock - local_clock."""
        server_time = self.server_now()
        if server_time is None:
            return 0.0
        return server_time - now()

    # -- seat acquisition ------------------------------------------------
    def acquire_seat(self) -> bool:
        while True:
            if self.stop_path.exists():
                self.set(phase="finished", status="finished", result="stopped_before_start",
                         note="cancelled while waiting for the seat",
                         lease_released_at=now())
                self.event("cancelled_in_queue")
                return False
            code, body = self.lic("/lease/acquire", "POST", {"run_id": self.run_id}, timeout=10)
            if code == 201:
                lease = body["lease"]
                offset = self.estimate_clock_offset()
                self.set(
                    phase="running", status="running",
                    lease_id=lease["lease_id"],
                    lease_seconds=lease["lease_seconds"],
                    lease_server_expires_at=lease["expires_at"],
                    lease_expires_at=lease["expires_at"] + offset,
                    clock_offset=offset,
                    acquired_at=now(),
                )
                self.event("seat_acquired", {"lease_id": lease["lease_id"],
                                             "expires_at": lease["expires_at"],
                                             "clock_offset": offset})
                return True
            if code == 409:
                seat = body.get("holder", {})
                self.event("seat_busy",
                           {"holder_run": seat.get("run_id"),
                            "holder_lease_left": seat.get("seconds_left")})
                time.sleep(1.0)
                continue
            self.event("acquire_error", {"status": code, "body": body})
            time.sleep(1.0)

    # -- job execution ---------------------------------------------------
    def spawn_job(self) -> None:
        cfg = read_json(self.work / "config.json")
        main = subprocess.Popen(
            [sys.executable, SIM, "--work-dir", str(self.work),
             "--run-id", self.run_id,
             "--exit-after", str(cfg.get("exit_after", 8)),
             "--linger", str(cfg.get("linger", 6))],
            start_new_session=False, close_fds=True,
            stdout=open(self.work / "main.log", "ab"),
            stderr=subprocess.STDOUT,
        )
        self.main_popen = main
        self.set(main_pid=main.pid, main_started_at=now())
        self.event("main_spawned", {"pid": main.pid})

    def refresh_pids(self) -> None:
        main_state = read_json(self.work / "main.json")
        child_state = read_json(self.work / "child.json")
        child_pid = child_state.get("pid") or self.live.get("child_pid")
        if child_state.get("pid") and not self.live.get("child_pid"):
            self.event("child_discovered", {"pid": child_state["pid"]})
        main_alive = pid_alive(self.live.get("main_pid"))
        child_alive = pid_alive(child_pid)
        fields = {"child_pid": child_pid}
        main_seen_done = main_state.get("status") == "done"
        child_seen_done = child_state.get("status") == "done"
        # The state files are refreshed by the process itself, then the
        # /proc entry may vanish.  Record exactly one exit event per PID.
        if not self.live.get("main_exited_at"):
            if main_seen_done:
                fields["main_exited_at"] = main_state.get("finished") or now()
                self.event("main_exited", {"pid": self.live.get("main_pid"),
                                            "natural": True})
            elif not main_alive and self.live.get("main_pid"):
                fields["main_exited_at"] = now()
                self.event("main_exited", {"pid": self.live.get("main_pid"),
                                            "natural": False})
        if not self.live.get("child_exited_at"):
            if child_seen_done:
                fields["child_exited_at"] = child_state.get("finished") or now()
                self.event("child_exited", {"pid": child_pid, "natural": True})
            elif not child_alive and self.live.get("child_pid"):
                fields["child_exited_at"] = now()
                self.event("child_exited", {"pid": child_pid, "natural": False})
        if main_alive or child_alive:
            fields["all_processes_gone"] = False
        elif child_pid or child_state.get("pid"):
            fields["all_processes_gone"] = True
            if not self.live.get("all_gone_at"):
                fields["all_gone_at"] = now()
        else:
            # Child has not registered yet.  If the main process is already
            # gone and no child ever appeared, treat the child as never started
            # after a short grace period; otherwise it is not gone.
            main_exited = fields.get("main_exited_at") or self.live.get("main_exited_at")
            grace_expired = main_exited and now() - main_exited > 3.0
            fields["all_processes_gone"] = bool(grace_expired)
            if grace_expired and not self.live.get("all_gone_at"):
                fields["all_gone_at"] = now()
        self.set(**fields)

    # -- renewal ---------------------------------------------------------
    def schedule_renewal(self) -> None:
        live = self.snapshot()
        if live.get("renewal_pending") or not live.get("lease_id"):
            return
        lease_secs = live.get("lease_seconds") or NOMINAL_LEASE
        left = live["lease_expires_at"] - now()
        # renew once 60% of the lease remains: leaves room for a late answer
        if left > lease_secs * 0.6:
            return
        with self.renew_lock:
            if self.renew_thread and self.renew_thread.is_alive():
                return
            self.set(renewal_pending=True, renewal_requested_at=now(),
                     renewal_answered_at=None, renewal_revoked=False)
            self.event("renewal_requested", {"lease_left": round(left, 3)})
            self.renew_thread = threading.Thread(target=self._renew, daemon=True)
            self.renew_thread.start()
            self._renew_threads.append(self.renew_thread)

    def _renew(self) -> None:
        lease_id = self.snapshot()["lease_id"]
        before = self.snapshot()
        started_at = now()
        # Generous client timeout: the service may sit on the answer.
        code, body = self.lic(f"/lease/{lease_id}/renew", "POST", {},
                              timeout=max(30.0, float(self.snapshot().get("lease_seconds") or NOMINAL_LEASE) * 4))
        answered_at = now()
        granted = code == 200 and bool(body.get("granted"))
        reason = body.get("reason") or body.get("error") or f"http_{code}"
        fields = {"renewal_pending": False, "renewal_answered_at": answered_at,
                  "renewal_last_result": "granted" if granted else reason}
        if granted:
            # An answer is only usable if it arrived while the previous lease
            # was still in force.  Check both the service's own answered_at
            # timestamp and our local expiry, so a late (or fabricated) grant
            # can never revive or extend a lease that already ran out.
            old_server_expiry = before.get("lease_server_expires_at")
            server_answered = body.get("answered_at")
            late_by_server = (old_server_expiry is not None and server_answered is not None
                              and float(server_answered) >= float(old_server_expiry))
            late_by_local = answered_at >= (before.get("lease_expires_at") or float("inf"))
            if late_by_server or late_by_local:
                fields["renewal_last_result"] = "granted_after_lease_expired"
                fields["renewal_revoked"] = True
            else:
                # Re-map the granted expiry onto the local clock using the
                # offset captured at acquisition.  The service is the authority.
                offset = before.get("clock_offset") or 0.0
                fields["lease_server_expires_at"] = body.get("expires_at")
                fields["lease_expires_at"] = float(body["expires_at"]) + offset
        else:
            fields["renewal_last_result"] = reason
        self.set(**fields)
        detail = {"reason": reason,
                  "requested_at": started_at,
                  "server_answered_at": body.get("answered_at"),
                  "expires_at": body.get("expires_at"),
                  "next_expiry_local": fields.get("lease_expires_at")}
        kind = "renewal_granted" if granted else "renewal_refused"
        if fields.get("renewal_revoked"):
            kind = "renewal_grant_rejected_late"
        self.event(kind, detail)
        if (not granted and reason in ("expired_before_answer", "revoked", "released")) \
                or fields.get("renewal_revoked"):
            # The lease is gone.  Do not resume under any circumstances; the
            # main loop will move the job into its stopping phase.
            self.set(renewal_revoked=True)

    # -- stopping --------------------------------------------------------
    def begin_stop(self, reason: str) -> None:
        with self.lock:
            if self.live.get("phase") in ("stopping", "finished"):
                return
        self.set(phase="stopping", stop_reason=reason, stop_requested_at=now(),
                 status="stopping")
        self.event("stop_started", {"reason": reason})
        # On operator stop the lease may still be valid; abandon it explicitly.
        # On expiry do NOT mark it here: the lease already ran out, and the
        # service's own re-validation of any in-flight renewal must be the one
        # that judges the late answer.
        if self.live.get("lease_id") and reason != "lease_expired":
            self.lic(f"/lease/{self.live['lease_id']}/mark_expired", "POST",
                     {"reason": reason}, timeout=10)
        self.signal_processes()

    def signal_processes(self) -> None:
        signals = self.snapshot().get("stop_signals") or [signal.SIGTERM]
        if isinstance(signals, str):
            signals = [signals]
        live = self.snapshot()
        for pid in (live.get("main_pid"), live.get("child_pid")):
            if pid and pid_alive(pid):
                for sig in signals:
                    try:
                        os.kill(pid, sig)
                        self.event(f"signal_{sig}_sent", {"pid": pid})
                    except ProcessLookupError:
                        break
                    except PermissionError as exc:
                        self.event("signal_permission_denied",
                                   {"pid": pid, "error": str(exc)})

    def force_kill(self) -> None:
        live = self.snapshot()
        for pid in (live.get("main_pid"), live.get("child_pid")):
            if pid and pid_alive(pid):
                try:
                    os.kill(pid, signal.SIGKILL)
                    self.event("sigkill_sent", {"pid": pid,
                                                "reason": "stop grace expired"})
                except ProcessLookupError:
                    pass

    # -- release ---------------------------------------------------------
    def release_seat(self) -> None:
        live = self.snapshot()
        pids = [p for p in (live.get("main_pid"), live.get("child_pid")) if p]
        alive = [p for p in pids if pid_alive(p)]
        if alive:
            self.event("release_blocked", {"live_pids": alive,
                                           "reason": "job processes still alive"})
            return False
        code, body = self.lic(
            f"/lease/{live['lease_id']}/release", "POST",
            {"processes_gone": True, "pids_checked": pids,
             "verified_at": now(), "reason": live.get("result") or "finished"},
            timeout=10)
        if code not in (200,):
            self.event("release_failed", {"status": code, "body": body})
            return False
        self.set(lease_released_at=now(), seat_released=True, released_at=now())
        self.event("seat_released", {"pids": pids,
                                     "attestation": body.get("released_at")})
        return True

    def finish(self) -> None:
        live = self.snapshot()
        # If a renewal answer is still in flight (deliberately late), wait for
        # it so the final state records exactly how the late answer was judged.
        # This never delays stopping; processes are already gone.
        for thread in list(self._renew_threads):
            thread.join(timeout=float(self.snapshot().get("lease_seconds") or NOMINAL_LEASE) * 4)
        live = self.snapshot()
        if live.get("renewal_thread_joined") is None:
            self.set(renewal_thread_joined=True)
        live = self.snapshot()
        if live.get("result") is None:
            if live.get("stop_reason") in ("lease_expired_before_answer",
                                           "lease_expired", "lease_revoked",
                                           "lease_released"):
                result = "stopped_lease_expired"
            elif live.get("stop_reason") == "operator":
                result = "stopped_by_operator"
            else:
                result = "completed"
            self.set(result=result, finished_at=now())
        live = self.snapshot()
        if live.get("lease_id") and not live.get("seat_released"):
            released = self.release_seat()
            if not released:
                self.set(phase="finished", status="finished",
                         note="all processes gone, but the seat release was refused")
                return
        self.set(phase="finished", status="finished", all_processes_gone=True)
        self.event("job_finished", {"result": self.live.get("result")})

    # -- main ------------------------------------------------------------
    def run(self) -> None:
        self.event("worker_started", {"pid": os.getpid()})
        if not self.acquire_seat():
            return
        self.spawn_job()
        hard_deadline = now() + 180.0  # safety net for stuck processes
        kill_escalated = False
        stop_lost_at: float | None = None
        while True:
            self.refresh_pids()
            live = self.snapshot()
            phase = live.get("phase")

            # Operator stop may arrive at any time while we still hold the seat.
            if self.stop_path.exists() and phase in ("waiting_seat", "running"):
                self.begin_stop("operator")
                live = self.snapshot()
                phase = live.get("phase")

            if phase == "running":
                # A refused/late renewal that proves the lease is gone stops
                # the job immediately.  A late *grant* never revives anything
                # because the expiry check below already ran.
                if live.get("renewal_revoked"):
                    self.begin_stop("lease_revoked")
                # Lease expiry: the job may not continue, even if a renewal
                # request is still in flight and might be answered soon.
                elif now() >= (live.get("lease_expires_at") or float("inf")):
                    self.begin_stop("lease_expired")
                else:
                    self.schedule_renewal()
                live = self.snapshot()
                phase = live.get("phase")

            if phase == "stopping":
                # Work that can no longer be licensed must also give up its
                # processes.  A graceful request goes first; a lingering
                # child is killed after the grace period.
                if stop_lost_at is None:
                    stop_lost_at = now()
                    self.signal_processes()
                elif not kill_escalated and now() >= stop_lost_at + STOP_GRACE_SECONDS:
                    kill_escalated = True
                    self.force_kill()

            live = self.snapshot()
            if live.get("all_processes_gone"):
                # give the process exit a moment to settle into the state
                # files, then finish under the still-valid (or expired) lease
                if live.get("phase") == "running":
                    self.set(phase="stopping", stop_reason="completed",
                             stop_requested_at=live.get("stop_requested_at") or now())
                    self.event("completed_naturally", {})
                self.finish()
                return

            if live.get("phase") == "finished":
                return

            if now() > hard_deadline + 60:
                self.set(phase="finished", status="finished",
                         note="worker gave up waiting for processes; seat stays held")
                self.event("worker_timeout")
                return

            time.sleep(0.2)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-id", required=True)
    ap.add_argument("--app-url", default="")
    ap.add_argument("--license", required=True)
    ap.add_argument("--jobs", required=True)
    args = ap.parse_args()
    worker = Worker(args.run_id, args.app_url, args.license, Path(args.jobs))
    try:
        worker.run()
    except Exception as exc:  # noqa: BLE001 - record, do not lose the seat silently
        worker.event("worker_crashed", {"error": repr(exc)})
        worker.set(phase="finished", status="finished", note=f"worker crashed: {exc!r}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
