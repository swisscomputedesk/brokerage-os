#!/usr/bin/env python3
"""agent_scorecard.py: Weekly: re-runs the test cases of every agent and reports what got worse.
"""
import io
import json
import subprocess
import sys
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bos_config as C
import llm_common

STATE = C.DATA / "state"
NOTIFY = C.NOTIFY


def main(send):
    lines, bad = ["Agent scorecard, last 7 days", ""], False
    try:
        import attachment_intake
        with redirect_stdout(io.StringIO()):
            good, total, fails = attachment_intake.evaluate()
        lines.append(f"Attachment filing golden set: {good}/{total} right")
        lines += [f"  wrong: {f[:150]}" for f in fails[:4]]
        bad = not total or good / total < 0.85
    except Exception as e:
        lines.append(f"Attachment filing golden set: could not run ({type(e).__name__}: {str(e)[:80]})")
        bad = True
    try:
        import re
        r = subprocess.run([sys.executable, str(Path(__file__).with_name("provider_eval.py")), "desk", "--models", "claude-sub"],
                           capture_output=True, text=True, timeout=1500)
        m = re.search(r"^claude-sub\s+(\d+)\s+(\d+)%", r.stdout, re.M)
        lines.append(f"Desk analyst golden set: {m.group(2)}% over {m.group(1)} questions" if m
                     else "Desk analyst golden set: could not run")
    except Exception as e:
        lines.append(f"Desk analyst golden set: could not run ({type(e).__name__})")
    rows = llm_common._rows(7)
    jobs = {}
    for r in rows:
        j = jobs.setdefault(r["job"].split(":")[0], {"n": 0, "fail": 0, "cost": 0.0, "denied": 0})
        j["n"] += 1
        j["fail"] += 0 if r.get("ok") else 1
        j["cost"] += r.get("cost_usd") or 0
        j["denied"] += len(r.get("denied") or [])
    lines += ["", f"LLM runs: {len(rows)}, failed {sum(j['fail'] for j in jobs.values())}, "
                  f"est. ${sum(j['cost'] for j in jobs.values()):.0f}"]
    for name, j in sorted(jobs.items(), key=lambda kv: -kv[1]["n"])[:12]:
        flag = f", {j['fail']} failed" if j["fail"] else ""
        flag += f", {j['denied']} tool calls denied" if j["denied"] else ""
        lines.append(f"  {name}: {j['n']} runs{flag}")
    try:
        import felix_lessons
        lines += [""] + felix_lessons.report(7)
    except Exception as e:
        lines.append(f"Felix corrections: could not run ({type(e).__name__}: {str(e)[:80]})")
    waiting = []
    try:
        waiting.append(f"{len(json.loads((STATE / 'task_gate.json').read_text()).get('pending', []))} task-intake items (P numbers)")
    except Exception:
        pass
    try:
        waiting.append(f"{len(json.loads((STATE / 'attachment_intake.json').read_text()).get('pending', {}))} attachment prompts in #admin")
    except Exception:
        pass
    if waiting:
        lines += ["", "Waiting on you: " + ", ".join(waiting)]
    text = "\n".join(lines)
    print(text)
    if send:
        subprocess.run([str(NOTIFY), text[:3800]], timeout=60, check=False)
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main("--send" in sys.argv)
