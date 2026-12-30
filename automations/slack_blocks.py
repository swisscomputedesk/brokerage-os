#!/usr/bin/env python3
"""slack_blocks.py: Turns Slack rich text and forwarded messages into plain text.
"""
import html
import re

_WS = re.compile(r"\s+")


def _norm(s):
    return _WS.sub(" ", html.unescape(s or "")).strip().lower()


def _leaf(node):
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return "".join(_leaf(x) for x in node)
    if not isinstance(node, dict):
        return ""
    if node.get("type") in ("text", "plain_text", "mrkdwn", "raw_text") and isinstance(node.get("text"), str):
        return node["text"]
    if node.get("type") == "link":
        return node.get("text") or node.get("url") or ""
    return "".join(_leaf(node.get(k)) for k in ("text", "elements", "fields") if node.get(k) is not None)


def block_lines(blocks):
    out = []
    for b in blocks or []:
        if not isinstance(b, dict) or b.get("type") == "rich_text":
            continue
        if b.get("type") == "table":
            for row in b.get("rows") or []:
                cells = [_WS.sub(" ", _leaf(c)).strip() for c in row]
                if any(cells):
                    out.append(" | ".join(cells))
            continue
        for part in ([b.get("text")] if b.get("text") else []) + list(b.get("fields") or []) + list(b.get("elements") or []):
            t = _WS.sub(" ", _leaf(part)).strip()
            if t:
                out.append(t)
    return out


def full_text(m):
    text = m.get("text") or ""
    have = _norm(text)
    extra = [ln for ln in block_lines(m.get("blocks")) if _norm(ln) and _norm(ln) not in have]
    if sum(len(x) for x in extra) < 20:
        return text
    return (text + "\n" + "\n".join(extra)).strip()


def fold(payload):
    for m in (payload or {}).get("messages") or []:
        if isinstance(m, dict) and m.get("blocks") and not m.get("_blocks_folded"):
            m["text"] = full_text(m)
            m["_blocks_folded"] = True
    return payload
