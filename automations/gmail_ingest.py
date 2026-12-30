#!/usr/bin/env python3
"""gmail_ingest.py: Small helpers to read a Gmail message: headers, text body, attachments.
"""
import base64
import re
import sys
from pathlib import Path



def gmail_service(account, tag="gmail_ingest"):
    try:
        from google_client import gmail
        return gmail(account)
    except SystemExit as e:
        print(f"[{tag}] google-access not ready: {e}", file=sys.stderr)
        return None
    except Exception as e:
        print(f"[{tag}] gmail auth failed: {e}", file=sys.stderr)
        return None


def ensure_label(svc, name):
    for lab in svc.users().labels().list(userId="me").execute().get("labels", []) or []:
        if lab.get("name") == name:
            return lab["id"]
    made = svc.users().labels().create(userId="me", body={
        "name": name, "labelListVisibility": "labelHide",
        "messageListVisibility": "show"}).execute()
    return made["id"]


def unprocessed_query(query, label_name):
    return f"({query}) -label:{label_name}"


def list_messages(svc, query, max_messages=25):
    r = svc.users().messages().list(userId="me", q=query,
                                    maxResults=int(max_messages)).execute()
    return list(reversed(r.get("messages", []) or []))


def mark_processed(svc, mid, label_id, archive=False, tag="gmail_ingest"):
    remove = ["UNREAD"] + (["INBOX"] if archive else [])
    try:
        svc.users().messages().modify(userId="me", id=mid, body={
            "addLabelIds": [label_id], "removeLabelIds": remove}).execute()
        return True
    except Exception as e:
        print(f"[{tag}] could not mark {mid} processed: {e}", file=sys.stderr)
        return False


def _b64(data):
    return base64.urlsafe_b64decode(data.encode("utf-8")) if data else b""


def walk_parts(payload):
    stack = [payload]
    while stack:
        p = stack.pop()
        yield p
        for sp in (p.get("parts") or []):
            stack.append(sp)


def message_text(svc, mid):
    msg = svc.users().messages().get(userId="me", id=mid, format="full").execute()
    payload = msg.get("payload", {}) or {}
    headers = {h.get("name", "").lower(): h.get("value", "")
               for h in payload.get("headers", []) or []}
    texts, html = [], ""
    for p in walk_parts(payload):
        data = (p.get("body") or {}).get("data")
        mt = p.get("mimeType", "") or ""
        if mt == "text/plain" and data:
            texts.append(_b64(data).decode("utf-8", "replace"))
        elif mt == "text/html" and data and not html:
            html = _b64(data).decode("utf-8", "replace")
    text = "\n".join(texts).strip()
    if not text and html:
        text = re.sub(r"\s+\n", "\n", re.sub(r"<[^>]+>", " ", html)).strip()
    return headers, text, msg.get("labelIds", []) or []
