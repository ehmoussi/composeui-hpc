#!/usr/bin/env python3
"""A fake solver, the reference workload of the examples and the tests.

It writes a log line per step, then ``result.json`` in its working folder, and exits with the
code it is given. It can hold memory until it ends. A case file, in JSON, can give these
settings in place of the options: ``steps``, ``step_time``, ``exit_code``, ``memory_mb`` and
``report``. With ``report``, it reports its progress and its residual to the app. It can be held
running until a file appears, and made to ignore ``TERM``:

    python3 solver.py --steps 3 --step-time 0.5 --exit-code 0
    python3 solver.py --memory 512
    python3 solver.py ../inputs/case.json
    python3 solver.py --wait-for release --ignore-term
    python3 solver.py --report
    python3 solver.py --version

It uses the standard library only, as a solver on a machine has nothing else. Its reports need
``composeui_hpc/runner/worker.py``, copied beside it as ``composeui_hpc_worker.py``.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import signal
import sys
import time
from pathlib import Path
from typing import Any

VERSION = "1.0"


def _say(line: str) -> None:
    # UTF-8 whatever the machine's locale, and at once: a reader follows the log in bytes
    sys.stdout.buffer.write(f"{line}\n".encode())
    sys.stdout.buffer.flush()


def _worker() -> Any:  # noqa: ANN401 (a module copied beside this one, or None)
    try:
        return importlib.import_module("composeui_hpc_worker")
    except ImportError:
        _say("no reports: composeui_hpc_worker.py isn't beside the solver")
        return None


def main(argv: list[str] | None = None) -> int:
    """Run the fake solver and return its exit code."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "case", nargs="?", type=Path, help="a JSON file of settings, in place of the options"
    )
    parser.add_argument("--steps", type=int, default=3, help="the number of steps")
    parser.add_argument("--step-time", type=float, default=0.0, help="seconds per step")
    parser.add_argument("--exit-code", type=int, default=0, help="the code to exit with")
    parser.add_argument("--memory", type=int, default=0, help="the MB of memory to hold")
    parser.add_argument("--wait-for", type=Path, help="wait until this file exists, then end")
    parser.add_argument("--ignore-term", action="store_true", help="ignore TERM, as a hung run")
    parser.add_argument("--report", action="store_true", help="report the progress and residual")
    parser.add_argument("--version", action="version", version=f"fake solver {VERSION}")
    args = parser.parse_args(argv)
    if args.case is not None:
        case = json.loads(args.case.read_text(encoding="utf-8"))
        args.steps = int(case.get("steps", args.steps))
        args.step_time = float(case.get("step_time", args.step_time))
        args.exit_code = int(case.get("exit_code", args.exit_code))
        args.memory = int(case.get("memory_mb", args.memory))
        args.report = bool(case.get("report", args.report))
    if args.ignore_term:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    threads = os.environ.get("OMP_NUM_THREADS", "1")
    # the cores it may run on: taskset's, where the system tells them
    affinity = getattr(os, "sched_getaffinity", None)
    cores = ",".join(map(str, sorted(affinity(0)))) if affinity is not None else "?"
    _say(f"fake solver · {threads} threads · {args.steps} steps · cores {cores}")
    # filled, not only reserved: the system counts only the pages written
    held = b"x" * (args.memory << 20)
    if held:
        _say(f"holding {args.memory} MB")
    worker = _worker() if args.report else None
    for step in range(1, args.steps + 1):
        time.sleep(args.step_time)
        residual = 10.0**-step
        _say(f"step {step}/{args.steps} · residual {residual:.1e}")
        if worker is not None:
            worker.report_progress(step, args.steps, "Solving")
            worker.report_metrics(step, residual=residual)
    if args.wait_for is not None:
        _say(f"waiting for {args.wait_for}")
        while not args.wait_for.exists():
            time.sleep(0.05)
    Path("result.json").write_text(json.dumps({"steps": args.steps, "threads": threads}) + "\n")
    _say(f"done, exit code {args.exit_code}")
    del held
    return int(args.exit_code)


if __name__ == "__main__":
    sys.exit(main())
