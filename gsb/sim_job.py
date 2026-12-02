#!/usr/bin/env python3
"""Sample GSB job: starts a real main Linux process and a real child Linux process.

The main process reports its own completion via a state file. The child process
sleeps for a configurable amount of time and then exits by itself -- it is *not*
killed by the manager. This is exactly the "child outlives the parent" case that
must be able to delay the next job's seat.

Usage:
    sim_job.py --work-dir DIR --run-id ID --exit-after SECONDS --linger SECONDS
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path


def atomic_write(path: Path, payload: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(tmp, path)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--work-dir", required=True)
    ap.add_argument("--run-id", required=True)
    ap.add_argument("--exit-after", type=float, default=2.0,
                    help="how long the main process runs (seconds)")
    ap.add_argument("--linger", type=float, default=6.0,
                    help="how long the child process keeps running after the main process stops")
    args = ap.parse_args()

    work = Path(args.work_dir)
    work.mkdir(parents=True, exist_ok=True)
    main_state = work / "main.json"
    child_state = work / "child.json"

    # The child is a genuine separate Linux process. It deliberately ignores a
    # graceful shutdown request so that a "stopping" phase must wait for it.
    child = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()),
         "child", "--work-dir", str(work),
         "--linger", str(args.linger), "--exit-after", str(args.exit_after)],
        start_new_session=True,
        close_fds=True,
    )
    atomic_write(child_state, {"pid": child.pid, "status": "running",
                               "ledger": "child", "started": time.time()})
    atomic_write(main_state, {"pid": os.getpid(), "status": "running",
                              "ledger": "main", "started": time.time()})

    deadline = time.time() + args.exit_after
    while time.time() < deadline:
        time.sleep(0.1)

    atomic_write(main_state, {"pid": os.getpid(), "status": "done",
                              "ledger": "main", "exit_code": 0,
                              "finished": time.time()})
    print("main process finished", flush=True)
    return 0


def child_main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--work-dir", required=True)
    ap.add_argument("--linger", type=float, required=True)
    ap.add_argument("--exit-after", type=float, required=True)
    args = ap.parse_args()

    work = Path(args.work_dir)
    state = work / "child.json"
    try:
        existing = json.loads(state.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        existing = {}
    atomic_write(state, {**existing, "pid": os.getpid(), "status": "running",
                         "ledger": "child"})

    def on_term(signum, frame):  # graceful request deliberately ignored
        atomic_write(state, {**json.loads(state.read_text(encoding="utf-8")),
                             "status": "ignoring_graceful_shutdown",
                             "term_seen_at": time.time()})

    signal.signal(signal.SIGTERM, on_term)

    # Linger means: keep running for `linger` seconds *after* the main process
    # would have exited, so the child truly outlives the parent.
    deadline = time.time() + args.exit_after + args.linger
    while time.time() < deadline:
        time.sleep(0.1)

    atomic_write(state, {"pid": os.getpid(), "status": "done", "ledger": "child",
                         "exit_code": 0, "finished": time.time()})
    print("child process finished", flush=True)
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "child":
        sys.argv.pop(1)
        raise SystemExit(child_main())
    raise SystemExit(main())
