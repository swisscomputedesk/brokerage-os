#!/usr/bin/env python3
"""task_add.py: capture one task from anywhere. task_add.py "Send Acme the contract" --due 2026-01-15

Goes through task_gate.py, so a task that is already open is not added twice."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import task_gate

if __name__ == "__main__":
    sys.argv = ["task_gate.py", "add"] + sys.argv[1:]
    sys.exit(task_gate.main())
