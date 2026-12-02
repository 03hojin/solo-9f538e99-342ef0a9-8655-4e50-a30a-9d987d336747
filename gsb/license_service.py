#!/usr/bin/env python3
"""Local floating-licence service for the GSB two-job demo.

One floating seat.  A job acquires the seat by getting a lease, keeps it alive
by renewing before the lease expires, and only hands the seat back after the
runner has proven that every process of the previous job (main + child) is gone.

The service intentionally supports answering a renewal *late*: an admin can
ask it to sit on the next renewal answer for N seconds.  The answer is
re-validated at reply time, so an approval that would arrive after the lease
expired is turned into a refusal and the lease is revoked.  A revoked or
expired lease can never be restored; it can only be released.

Run:  python3 -I gsb/license_service.py
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid

from flask import Flask, jsonify, request

LEASE_SECONDS = float(os.environ.get("LEASE_SECONDS", "10"))
DB_PATH = os.environ.get("LICENSE_DB", "/tmp/gsb-license.sqlite3")
PORT = int(os.environ.get("LICENSE_PORT", "5001"))
HOST = os.environ.get("LICENSE_HOST", "0.0.0.0")

app = Flask(__name__)
_lock = threading.RLock()

_db = sqlite3.connect(DB_PATH, check_same_thread=False)
_db.execute("PRAGMA journal_mode=WAL")
_db.execute(
    """CREATE TABLE IF NOT EXISTS leases (
        id TEXT PRIMARY KEY, run_id TEXT NOT NULL, status TEXT NOT NULL,
        lease_seconds REAL NOT NULL, expires_at REAL NOT NULL,
        created_at REAL NOT NULL, released_at REAL,
        release_attestation TEXT)"""
)
_db.execute(
    """CREATE TABLE IF NOT EXISTS events (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL,
        lease_id TEXT, run_id TEXT, kind TEXT NOT NULL, detail TEXT NOT NULL)"""
)
_db.commit()

# In-memory admin control: delay the answer of the next `remaining` renewal
# requests by `seconds` seconds.  `mode` says what the delayed answer is:
#   "refuse"     -- correct behaviour: re-validate, refuse if the lease expired
#   "grant_late" -- drill only: fabricate a grant even after expiry, to prove
#                   that the runner refuses to resume a job on a late answer
_delay = {"seconds": 0.0, "remaining": 0, "mode": "refuse"}


def _event(lease_id: str | None, run_id: str | None, kind: str, detail: dict | str) -> None:
    if not isinstance(detail, str):
        detail = json.dumps(detail, sort_keys=True)
    _db.execute(
        "INSERT INTO events (ts, lease_id, run_id, kind, detail) VALUES (?,?,?,?,?)",
        (time.time(), lease_id, run_id, kind, detail),
    )
    _db.commit()


def _occupied() -> dict | None:
    # Any lease that has not been released still occupies the seat -- including
    # a 'revoked' one.  A revoked lease can never be renewed or re-acquired,
    # but the previous job's processes may still be winding down, so the next
    # job must not get the seat until an explicit release proves all PIDs are
    # gone.
    row = _db.execute(
        "SELECT id, run_id, status, lease_seconds, expires_at, created_at, released_at "
        "FROM leases WHERE status IN ('held','revoked') ORDER BY created_at DESC LIMIT 1"
    ).fetchone()
    return _lease_row(row) if row else None


def _lease_row(row) -> dict:
    return {
        "lease_id": row[0],
        "run_id": row[1],
        "status": row[2],
        "lease_seconds": row[3],
        "expires_at": row[4],
        "created_at": row[5],
        "released_at": row[6],
        "seconds_left": max(0.0, round(row[4] - time.time(), 3)) if row[2] == "held" else 0.0,
    }


def _get_lease(lease_id: str) -> dict | None:
    row = _db.execute(
        "SELECT id, run_id, status, lease_seconds, expires_at, created_at, released_at "
        "FROM leases WHERE id = ?",
        (lease_id,),
    ).fetchone()
    return _lease_row(row) if row else None


@app.get("/healthz")
def healthz():
    return jsonify({"ok": True})


@app.get("/state")
def state():
    with _lock:
        occ = _occupied()
        rows = _db.execute(
            "SELECT seq, ts, lease_id, run_id, kind, detail FROM events "
            "ORDER BY seq DESC LIMIT 60"
        ).fetchall()
        history = [
            {"seq": r[0], "ts": r[1], "lease_id": r[2], "run_id": r[3],
             "kind": r[4], "detail": r[5]}
            for r in rows
        ]
        delay = dict(_delay)
    return jsonify({
        "server_time": time.time(),
        "lease_seconds": LEASE_SECONDS,
        "seat": occ,
        "delay": {"seconds": delay["seconds"], "remaining": delay["remaining"]},
        "history": history,
    })


@app.post("/lease/acquire")
def acquire():
    payload = request.get_json(silent=True) or {}
    run_id = str(payload.get("run_id") or "").strip()
    if not run_id:
        return jsonify({"error": "run_id is required"}), 400
    with _lock:
        occ = _occupied()
        if occ:
            _event(occ["lease_id"], occ["run_id"], "acquire_refused",
                   {"requested_run": run_id, "holder": occ["run_id"]})
            return jsonify({"error": "seat is occupied", "holder": occ}), 409
        now = time.time()
        lease_id = uuid.uuid4().hex
        expires = now + LEASE_SECONDS
        _db.execute(
            "INSERT INTO leases (id, run_id, status, lease_seconds, expires_at, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (lease_id, run_id, "held", LEASE_SECONDS, expires, now),
        )
        _db.commit()
        _event(lease_id, run_id, "acquired", {"expires_at": expires})
        lease = _get_lease(lease_id)
    return jsonify({"granted": True, "lease": lease}), 201


@app.get("/lease/<lease_id>")
def lease(lease_id: str):
    with _lock:
        got = _get_lease(lease_id)
    if not got:
        return jsonify({"error": "unknown lease"}), 404
    return jsonify(got)


@app.post("/lease/<lease_id>/renew")
def renew(lease_id: str):
    """Answer a renewal.  May be held back for a while; always re-validated.

    The delayed answer is normally a *re-validation*: if the lease expired
    while the answer was sitting in the queue, the answer is a refusal and the
    lease is revoked.  In the "grant_late" drill mode the body is instead a
    fabricated grant, so the drill can prove the *client* also refuses late
    grants.
    """
    requested_at = time.time()
    with _lock:
        got = _get_lease(lease_id)
        if not got:
            return jsonify({"granted": False, "reason": "unknown_lease"}), 200
        delay = 0.0
        mode = _delay["mode"]
        if _delay["remaining"] > 0:
            delay = _delay["seconds"]
            _delay["remaining"] -= 1
        _event(lease_id, got["run_id"], "renewal_requested",
               {"requested_at": requested_at, "planned_delay": delay,
                "mode": mode if delay else None})

    # Deliberately answer late without holding the lock.  The client keeps
    # running on the original lease until it either gets this answer or its
    # own deadline passes.
    if delay > 0:
        time.sleep(delay)

    answered_at = time.time()
    with _lock:
        got = _get_lease(lease_id)
        if not got:
            return jsonify({"granted": False, "reason": "unknown_lease",
                            "answered_at": answered_at}), 200
        if got["status"] in ("released", "revoked"):
            _event(lease_id, got["run_id"], "renewal_refused",
                   {"reason": got["status"], "answered_at": answered_at})
            return jsonify({"granted": False, "reason": got["status"],
                            "answered_at": answered_at}), 200
        if answered_at >= got["expires_at"]:
            if mode == "grant_late" and delay > 0:
                # Drill only: pretend the late answer was a success.
                fake_expires = answered_at + got["lease_seconds"]
                _event(lease_id, got["run_id"], "late_grant_fabricated",
                       {"expires_at": fake_expires, "answered_at": answered_at,
                        "note": "drill: service lies about a late grant"})
                return jsonify({"granted": True, "lease_id": lease_id,
                                "lease_seconds": got["lease_seconds"],
                                "expires_at": fake_expires,
                                "answered_at": answered_at,
                                "fabricated": True}), 200
            # The lease has already run out on the service's own clock.  The
            # answer is a refusal; the lease is marked revoked so no later
            # answer and no acquisition can revive it.
            _db.execute("UPDATE leases SET status='revoked' WHERE id=?", (lease_id,))
            _db.commit()
            _event(lease_id, got["run_id"], "renewal_refused",
                   {"reason": "expired_before_answer",
                    "expires_at": got["expires_at"], "answered_at": answered_at})
            return jsonify({"granted": False, "reason": "expired_before_answer",
                            "expires_at": got["expires_at"],
                            "answered_at": answered_at}), 200
        new_expires = answered_at + got["lease_seconds"]
        _db.execute("UPDATE leases SET expires_at=? WHERE id=?", (new_expires, lease_id))
        _db.commit()
        _event(lease_id, got["run_id"], "renewal_granted",
               {"expires_at": new_expires, "answered_at": answered_at})
    return jsonify({"granted": True, "lease_id": lease_id,
                    "lease_seconds": got["lease_seconds"],
                    "expires_at": new_expires, "answered_at": answered_at}), 200


@app.post("/lease/<lease_id>/mark_expired")
def mark_expired(lease_id: str):
    payload = request.get_json(silent=True) or {}
    reason = str(payload.get("reason") or "lease_expired")
    with _lock:
        got = _get_lease(lease_id)
        if not got:
            return jsonify({"error": "unknown lease"}), 404
        if got["status"] == "held":
            _db.execute("UPDATE leases SET status='revoked' WHERE id=?", (lease_id,))
            _db.commit()
            _event(lease_id, got["run_id"], "revoked", {"reason": reason})
        got = _get_lease(lease_id)
    return jsonify(got)


@app.post("/lease/<lease_id>/release")
def release(lease_id: str):
    """Free the seat.  Only accepted with proof that all job processes are gone."""
    payload = request.get_json(silent=True) or {}
    gone = bool(payload.get("processes_gone"))
    pids = payload.get("pids_checked") or []
    verified_at = payload.get("verified_at")
    reason = str(payload.get("reason") or "completed")
    if not gone or not pids or not verified_at:
        return jsonify({"error": "release requires proof that all processes are gone",
                        "processes_gone": gone, "pids_checked": pids}), 412
    with _lock:
        got = _get_lease(lease_id)
        if not got:
            return jsonify({"error": "unknown lease"}), 404
        if got["status"] not in ("held", "revoked"):
            return jsonify({"error": "lease already released", "lease": got}), 409
        now = time.time()
        attestation = json.dumps({"pids_checked": pids, "verified_at": verified_at,
                                  "reason": reason})
        _db.execute(
            "UPDATE leases SET status='released', released_at=?, release_attestation=? "
            "WHERE id=?",
            (now, attestation, lease_id),
        )
        _db.commit()
        _event(lease_id, got["run_id"], "released",
               {"reason": reason, "pids": pids, "verified_at": verified_at})
        got = _get_lease(lease_id)
    return jsonify(got)


@app.post("/admin/delay_renewal")
def delay_renewal():
    payload = request.get_json(silent=True) or {}
    try:
        seconds = float(payload.get("seconds", 0))
        count = int(payload.get("count", 1))
    except (TypeError, ValueError):
        return jsonify({"error": "seconds/count must be numbers"}), 400
    mode = str(payload.get("mode") or "refuse")
    if mode not in ("refuse", "grant_late"):
        return jsonify({"error": "mode must be 'refuse' or 'grant_late'"}), 400
    if seconds < 0 or seconds > 600 or count < 0 or count > 10:
        return jsonify({"error": "seconds must be 0..600, count 0..10"}), 400
    with _lock:
        _delay["seconds"] = seconds
        _delay["remaining"] = count
        _delay["mode"] = mode
        _event(None, None, "delay_armed",
               {"seconds": seconds, "count": count, "mode": mode})
    return jsonify({"ok": True, "delay": dict(_delay)})


@app.post("/admin/reset")
def admin_reset():
    with _lock:
        _db.execute("DELETE FROM leases")
        _db.execute("DELETE FROM events")
        _db.commit()
        _delay["seconds"] = 0.0
        _delay["remaining"] = 0
    return jsonify({"ok": True, "lease_seconds": LEASE_SECONDS})


if __name__ == "__main__":
    app.run(host=HOST, port=PORT, threaded=True, debug=False, use_reloader=False)
