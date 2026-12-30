#!/usr/bin/env python3
"""capacity_common.py: Google Sheets with a shared budget per minute and retries that never repeat an unsafe write.
"""
import json
import os
import socket
import tempfile
from pathlib import Path

BUDGET_FILE = "/tmp/bos-sheets-budget.json"
BUDGET_PER_MIN = {"read": 45, "write": 45}
HTTP_TIMEOUT = 90
GOOGLE_RETRIES = 6
CALL_DEADLINE = 180

if socket.getdefaulttimeout() is None:
    socket.setdefaulttimeout(HTTP_TIMEOUT)

def repeat_safe(method, uri):
    if method in ("GET", "HEAD", "PUT", "PATCH"):
        return True
    return "/values:batchUpdate" in uri or "/values:batchGet" in uri or "/values:batchClear" in uri


def budget_kind(method, uri):
    if "sheets.googleapis.com" not in uri:
        return None
    return "read" if method == "GET" or ":batchGet" in uri or ("/values/" in uri and method == "GET") else "write"


def acquire(kind, path=BUDGET_FILE, limit=None, clock=None, sleep=None):
    import fcntl
    import time
    clock, sleep = clock or time.time, sleep or time.sleep
    limit = limit or BUDGET_PER_MIN[kind]
    while True:
        with open(path, "a+") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            f.seek(0)
            try:
                b = json.loads(f.read() or "{}")
            except ValueError:
                b = {}
            now = clock()
            slots = [t for t in b.get(kind, []) if now - t < 60]
            if len(slots) < limit:
                slots.append(now)
                b[kind] = slots
                f.seek(0)
                f.truncate()
                f.write(json.dumps(b))
                return 0.0
            wait = 60 - (now - min(slots)) + 0.05
        sleep(min(max(wait, 0.05), 5))


def _retry_delay(attempt):
    import random
    return min(64, 2 ** attempt) * (0.5 + random.random())


try:
    from googleapiclient import http as _gapi_http
    from googleapiclient.errors import HttpError as _HttpError

    if not getattr(_gapi_http.HttpRequest.execute, "_capacity_retry", False):
        _execute = _gapi_http.HttpRequest.execute

        def _execute_with_retries(self, http=None, num_retries=0):
            import time
            safe = repeat_safe(self.method, self.uri)
            kind = budget_kind(self.method, self.uri)
            start = time.time()
            for attempt in range(GOOGLE_RETRIES + 1):
                last = attempt == GOOGLE_RETRIES or time.time() - start > CALL_DEADLINE
                if kind:
                    try:
                        acquire(kind)
                    except OSError:
                        pass
                try:
                    return _execute(self, http=http, num_retries=0)
                except _HttpError as e:
                    status = getattr(e.resp, "status", 0)
                    if last or not (status == 429 or (status >= 500 and safe)):
                        raise
                except (socket.timeout, TimeoutError, ConnectionError, OSError):
                    if last or not safe:
                        raise
                time.sleep(min(_retry_delay(attempt), max(0.0, CALL_DEADLINE - (time.time() - start))))

        _execute_with_retries._capacity_retry = True
        _gapi_http.HttpRequest.execute = _execute_with_retries
except ImportError:
    pass


class StateCorrupt(RuntimeError):
    pass


def _parse(path):
    return json.loads(Path(path).read_text())


def load_json(path, default=None):
    path = Path(path)
    bak = path.with_name(path.name + ".bak")
    if not path.exists():
        if bak.exists():
            os.replace(bak, path)
        else:
            return json.loads(json.dumps(default)) if default is not None else None
    try:
        return _parse(path)
    except (ValueError, OSError) as e:
        try:
            data = _parse(bak)
        except (ValueError, OSError):
            raise StateCorrupt(f"{path} is corrupt ({e}) and has no readable .bak; refusing to start "
                               f"from empty state. Fix or restore the file by hand.") from e
        try:
            Path(path).rename(path.with_name(path.name + ".corrupt"))
        except FileNotFoundError:
            pass
        save_json(path, data, backup=False)
        return data


def save_json(path, data, backup=True, **dump_kw):
    path = Path(path)
    dump_kw.setdefault("ensure_ascii", False)
    dump_kw.setdefault("indent", 1)
    text = json.dumps(data, **dump_kw)
    json.loads(text)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if backup and path.exists():
            try:
                _parse(path)
                os.replace(path, path.with_name(path.name + ".bak"))
            except (ValueError, OSError):
                pass
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def write_text_atomic(path, text):
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if path.exists():
            os.chmod(tmp, path.stat().st_mode & 0o777)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def append_jsonl(path, rows):
    if not rows:
        return
    import fcntl
    blob = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    with open(path, "a") as f:
        fcntl.lockf(f, fcntl.LOCK_EX)
        f.write(blob)
        f.flush()
        os.fsync(f.fileno())


def read_jsonl(path):
    out = []
    p = Path(path)
    if not p.exists():
        return out
    for line in p.read_text().splitlines():
        if line.strip():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    return out
