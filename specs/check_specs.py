r"""Check each TLA+ spec of specs/ in every state it reaches, then the real code's runs.

`make specs` runs it with everystate, the model checker that it downloads:

    python specs/check_specs.py everystate PATH

Each spec, `Name.tla` with its properties in `Name.cfg`, must find what its `.cfg` records
(`\* checked: N distinct states, depth D`): a checker that misses states finds fewer, and
passes a broken spec. Change the line with the spec. Then each spec with a recorder of
`RECORDERS` records runs of the real code, and everystate checks that the spec allows each.

CI checks the same numbers with TLC too, TLA+'s first model checker (no runs: TLC has no such
check):

    python specs/check_specs.py tlc PATH/tla2tools.jar
"""

from __future__ import annotations

import importlib
import re
import subprocess
import sys
import tempfile
from pathlib import Path

SPECS = Path(__file__).resolve().parent

#: the module of specs/ that records runs of the real code, for each spec that has one: its
#: `record(folder)` writes each run as a trace that `everystate conform` reads
RECORDERS = {
    "AttemptLog": "attempt_log_traces",
    "Bookings": "bookings_traces",
    "Inputs": "inputs_traces",
    "Login": "login_traces",
    "LoginScreen": "login_screen_traces",
    "MachineEdit": "machine_edit_traces",
    "Queue": "queue_traces",
    "Records": "records_traces",
    "Retrieval": "retrieval_traces",
    "Retries": "retries_traces",
    "RunEnd": "run_end_traces",
    "RunFolder": "run_folder_traces",
    "SlurmEnd": "slurm_end_traces",
    "SlurmStart": "slurm_start_traces",
    "TwoApps": "two_apps_traces",
    "WindowsEnd": "windows_end_traces",
    "WindowsStart": "windows_start_traces",
}

#: the steps of the spec that the code can take between two lines of a trace: a launch books,
#: starts run.sh, and waits for its pid, before a recorder can read anything. A send that loses
#: its answer ends, and removes its folder or keeps it
HIDDEN_STEPS = 4

#: the end of a run takes more: run.sh starts watch.py, which starts the command, before a recorder
#: can read anything. So does a SLURM job, from its submission to its command. So does a send whose
#: input the machine looks for, copies, or gets and keeps
MORE_HIDDEN_STEPS = {
    "Inputs": 7,
    "RunEnd": 6,
    "SlurmEnd": 8,
    "SlurmStart": 8,
    "WindowsEnd": 9,
    "WindowsStart": 6,
}

#: the spec's states that can match one line of a trace, before the check gives up. Two cancels that
#: cross the end of a SLURM job pass everystate's own limit of 100000
MOST_MATCHES = 1_000_000

#: the specs whose traces name each step: none is hidden
NAMES_STEPS = {"Queue"}

_CHECKED = re.compile(r"^\\\* checked: (\d+) distinct states, depth (\d+)$", re.MULTILINE)
# TLC's last lines, which everystate writes the same
_FOUND = re.compile(
    r"^\d+ states generated, (\d+) distinct states found, 0 states left on queue\.$", re.MULTILINE
)
_DEPTH = re.compile(r"^The depth of the complete state graph search is (\d+)\.$", re.MULTILINE)


def _command(checker: str, tool: str, name: str) -> list[str]:
    config, spec = str(SPECS / f"{name}.cfg"), str(SPECS / f"{name}.tla")
    if checker == "everystate":
        return [tool, "-config", config, spec]
    states = str(SPECS / "vendor" / "states" / name)
    tlc = ["java", "-XX:+UseParallelGC", "-cp", tool, "tlc2.TLC", "-cleanup"]
    return [*tlc, "-metadir", states, "-config", config, spec]


def _report(*lines: str) -> None:
    """Write what the command found: its output."""
    sys.stdout.write("".join(line + "\n" for line in lines))


def _check(checker: str, tool: str, name: str) -> bool:
    """Check one spec; print the checker's report when it fails or finds other numbers."""
    done = subprocess.run(  # noqa: S603 (the checker given to the command, on specs/)
        _command(checker, tool, name), capture_output=True, text=True, check=False
    )
    found, depth = _FOUND.search(done.stdout), _DEPTH.search(done.stdout)
    if done.returncode != 0 or found is None or depth is None:
        _report(
            done.stdout + done.stderr, f"{name}: {checker} found an error (exit {done.returncode})"
        )
        return False
    numbers = f"{found[1]} distinct states, depth {depth[1]}"
    checked = _CHECKED.search((SPECS / f"{name}.cfg").read_text("utf-8"))
    if checked is None or (found[1], depth[1]) != checked.groups():
        recorded = "no such line" if checked is None else checked[0]
        _report(f"{name}: {checker} found {numbers}; {name}.cfg has {recorded}")
        return False
    _report(f"{name}: {numbers}")
    return True


def _conform(everystate: str, name: str, recorder: str) -> bool:
    """Record the real code's runs of `name`, and check that the spec allows each."""
    # the repository too: the recorders of Windows use the fake one of tests/
    sys.path[:0] = [str(SPECS), str(SPECS.parent)]
    record = importlib.import_module(recorder).record
    passed = True
    with tempfile.TemporaryDirectory() as folder:
        traces: list[Path] = record(Path(folder))
        for trace in traces:
            hidden = 0 if name in NAMES_STEPS else MORE_HIDDEN_STEPS.get(name, HIDDEN_STEPS)
            options = ["-hidden", str(hidden), "-limit", str(MOST_MATCHES), "-trace", str(trace)]
            done = subprocess.run(  # noqa: S603 (everystate, given to the command)
                [everystate, "conform", *options, str(SPECS / f"{name}.tla")],
                capture_output=True,
                text=True,
                check=False,
            )
            if done.returncode != 0:
                _report(
                    done.stdout + done.stderr,
                    f"{name}: the run {trace.stem} is not one the spec allows",
                )
                passed = False
    if passed:
        _report(f"{name}: the spec allows the {len(traces)} runs of the code")
    return passed


def main(argv: list[str]) -> int:
    """Check every spec with the checker of `argv`; return the exit code."""
    if len(argv) != 2 or argv[0] not in {"everystate", "tlc"}:  # noqa: PLR2004 (checker and path)
        _report(__doc__ or "")
        return 2
    checker, tool = argv
    names = sorted(config.stem for config in SPECS.glob("*.cfg"))
    if not RECORDERS.keys() <= set(names):
        _report(f"specs/ has the specs {names}, and recorders for {sorted(RECORDERS)}")
        return 1
    # each spec reported before failing
    passed = [_check(checker, tool, name) for name in names]
    if checker == "everystate":
        passed += [_conform(tool, name, RECORDERS[name]) for name in names if name in RECORDERS]
    return 0 if all(passed) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
