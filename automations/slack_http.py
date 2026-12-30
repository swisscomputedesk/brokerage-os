#!/usr/bin/env python3
"""slack_http.py: Slack requests with retries when Slack asks to slow down.
"""
import random
import time
import urllib.error
import urllib.request

TRIES = 4
MAX_WAIT = 40


def urlopen(req, timeout=30, tries=TRIES, max_wait=MAX_WAIT):
    for i in range(tries):
        try:
            return urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            if e.code != 429 or i == tries - 1:
                raise
            try:
                wait = float(e.headers.get("Retry-After") or 5)
            except (TypeError, ValueError):
                wait = 5.0
            time.sleep(min(max_wait, wait) + random.uniform(0.2, 2.0))
