#!/usr/bin/env python3
"""jobrun.py: Wraps a scheduled command and records whether it succeeded: jobrun.py <name> <command>
"""
import fcntl
import bos_config as C
import json
import os
import subprocess
import sys
import time
from pathlib import Path

JOBS = C.DATA / "state" / "jobs"
SKIPPED = 75
CONFIG = 78
KEEP = 40


def record(name, start, rc, cmd):
    JOBS.mkdir(parents=True, exist_ok=True)
    p = JOBS / f"{name}.json"
    with open(JOBS / f".{name}.lock", "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            st = json.loads(p.read_text())
        except (OSError, ValueError):
            st = {}
        now = time.time()
        st["runs"] = (st.get("runs", []) + [[round(start), round(now - start, 1), rc]])[-KEEP:]
        st["cmd"] = cmd[:300]
        try:
            log = os.readlink("/proc/self/fd/1")
            st["log"] = log if log.startswith("/") and Path(log).is_file() else st.get("log")
        except OSError:
            pass
        if rc == 0:
            st["last_ok"], st["fails"] = now, 0
            st.pop("fail_since", None)
            st.pop("config", None)
        elif rc != SKIPPED:
            if not st.get("fails"):
                st["fail_since"] = start
            st["last_fail"], st["last_rc"], st["fails"] = now, rc, st.get("fails", 0) + 1
            st["config"] = rc == CONFIG
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(st))
        tmp.replace(p)


def main():
    args = sys.argv[1:]
    if len(args) < 2:
        raise SystemExit(__doc__)
    name = args.pop(0)
    if args[0] == "--":
        args.pop(0)
    start = time.time()
    try:
        rc = subprocess.call(args)
    except OSError as e:
        print(f"jobrun {name}: {e}", file=sys.stderr)
        rc = 127
    if rc < 0:
        rc = 128 - rc
    try:
        record(name, start, rc, " ".join(args))
    except Exception as e:
        print(f"jobrun {name}: could not record run: {e}", file=sys.stderr)
    sys.exit(rc)


if __name__ == "__main__":
    main()
