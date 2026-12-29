"""Record sends to a machine that keeps inputs, as traces of `Inputs.tla`.

Each trace sends, with the real `PlainProvider`, the runs `first` and `second`, each of its own
study, whose file has the content `coarse` or `fine` in both, to a machine in a `HOME` of its own.
After each step, it reads the store and the run folders from outside the code, and writes them with
the spec's variable names: a line of JSON per step. The recorder plays the command, which only
writes in its input. `check_specs.py` then asks everystate whether the spec allows each trace. It
needs Linux, as the machine does.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Optional

from bookings_traces import own_home
from typing_extensions import override

from composeui_hpc.runner.inputs import KEPT_INPUTS, SMALLEST_KEPT_BYTES, study_text
from composeui_hpc.runner.model import (
    ALL_CORES,
    SSH,
    Attempt,
    Command,
    Environment,
    LocalPath,
    Machine,
    RunRequest,
)
from composeui_hpc.runner.providers import PlainProvider
from composeui_hpc.runner.transfers import FileList, build_file_list
from composeui_hpc.runner.transport import (
    CommandTimeoutError,
    InputChangedError,
    LocalTransport,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from composeui_hpc.runner.transport import Completed

_CONTENTS = {name: name[:1].encode() * SMALLEST_KEPT_BYTES for name in ("coarse", "fine")}
_NAMES = {content: name for name, content in _CONTENTS.items()}
_CHANGED = b"what the command wrote"
_MESH = "mesh.med"


class _CutTransport(LocalTransport):
    """It loses the answer of the next `take`, once `cut`, or starts it later, once `late`."""

    cut = False
    late = False

    def __init__(self) -> None:
        super().__init__()
        self.held: list[tuple[Sequence[str], float, Optional[bytes]]] = []

    @override
    def run(
        self, command: Sequence[str], *, timeout: float, stdin: Optional[bytes] = None
    ) -> Completed:
        if self.late and "take" in command:
            self.late = False
            self.held.append((command, timeout, stdin))
            raise CommandTimeoutError(command, timeout)
        completed = super().run(command, timeout=timeout, stdin=stdin)
        if self.cut and "take" in command:
            self.cut = False
            raise CommandTimeoutError(command, timeout)
        return completed

    def start_the_held(self) -> None:
        """Run the `take` that was late."""
        command, timeout, stdin = self.held.pop()
        super().run(command, timeout=timeout, stdin=stdin)


class _Trace:
    """The studies, the machine that their runs go to, and the trace."""

    def __init__(self, home: Path) -> None:
        self.studies = {name: home / f"study-{name}" for name in ("first", "second")}
        self.workspace = home / "workspace"
        for study in self.studies.values():
            study.mkdir()
        self.store = self.workspace / KEPT_INPUTS
        self.transport = _CutTransport()
        machine = Machine(
            name="machine",
            kind=SSH(address="machine", cores=ALL_CORES),  # the local machine keeps no inputs
            workspace=PurePosixPath(self.workspace),
            tmpdir=PurePosixPath(home),
            environments=(Environment(name="any", path=PurePosixPath("/usr")),),
            keep_inputs_gb=1,
        )
        self.provider = PlainProvider(machine, self.transport, computer="laptop")
        new = {"step": "new", "try": 1, "listed": "nothing", "input": "nothing", "linked": False}
        self.runs: dict[str, dict[str, Any]] = {"first": dict(new), "second": dict(new)}
        self.lines: list[dict[str, Any]] = []
        self.edit("coarse")

    def log(self) -> None:
        """Write the studies' file, the store and the run folders as they are now."""
        store = {name: self._kept(study) for name, study in self.studies.items()}
        for name, run in self.runs.items():
            mesh = self.workspace / name / "inputs" / _MESH
            held = mesh.read_bytes() if mesh.exists() else None
            run["input"] = (
                "nothing"
                if held is None
                else _NAMES.get(held, "changed" if held == _CHANGED else "part")
            )
            run["linked"] = mesh.exists() and mesh.stat().st_nlink > 1
        file = _NAMES[(self.studies["first"] / _MESH).read_bytes()]
        runs = {name: dict(run) for name, run in self.runs.items()}
        self.lines.append({"state": {"file": file, "store": store, "run": runs}})

    def _kept(self, study: Path) -> dict[str, str]:
        text = study_text(LocalPath(str(study)), self.provider.computer)
        folder = self.store / hashlib.sha256(text.encode()).hexdigest()
        held = {}
        for name, content in _CONTENTS.items():
            kept = folder / hashlib.sha256(content).hexdigest()
            held[name] = _NAMES.get(kept.read_bytes(), "damaged") if kept.exists() else "nothing"
        return held

    def edit(self, content: str) -> None:
        for study in self.studies.values():
            (study / _MESH).write_bytes(_CONTENTS[content])
        self.log()

    def send(self, name: str, inputs: Optional[FileList] = None) -> None:
        """Send the run, of the study as it is, or of ``inputs``; log how it stands then."""
        run, study = self.runs[name], self.studies[name]
        if run["step"] == "new":
            run["listed"] = _NAMES[(study / _MESH).read_bytes()]
        elif run["step"] == "cut":
            run["try"] += 1
        request = RunRequest(
            machine="machine",
            environment="any",
            command=Command("true"),
            input_folder=LocalPath(str(study)),
        )
        folder = PurePosixPath(self.workspace) / name
        attempt = Attempt(run_id=name, number=1, request=request, folder=folder)
        try:
            self.provider.send(attempt, inputs or build_file_list(study).dated())
        except CommandTimeoutError:
            run["step"] = "cut"
        except InputChangedError:
            run["step"] = "failed"
        else:
            run["step"] = "sent"
        self.log()

    def compute(self, name: str) -> None:
        """Play the command of the run: it writes in its input, in place."""
        self.runs[name]["step"] = "computing"
        self.log()
        with (self.workspace / name / "inputs" / _MESH).open("r+b") as mesh:
            mesh.write(_CHANGED)
            mesh.truncate()
        self.log()


def _known_to_the_machine(trace: _Trace) -> None:
    """Send the same file twice: the first command changes its input, never the second's."""
    trace.send("first")
    trace.compute("first")
    trace.send("second")
    trace.compute("second")


def _edited_between_two_runs(trace: _Trace) -> None:
    """Edit the file: the machine keeps both contents."""
    trace.send("first")
    trace.edit("fine")
    trace.send("second")


def _edited_before_its_send(trace: _Trace) -> None:
    """Edit the file once the user clicked on Run: the machine has it, but the send fails."""
    trace.send("first")
    trace.runs["second"].update(listed="coarse", step="asked")
    inputs = build_file_list(trace.studies["second"]).dated()
    trace.log()
    trace.edit("fine")
    trace.send("second", inputs)


def _damaged_on_the_disk(trace: _Trace) -> None:
    """Damage the copy: the file is sent, and kept again."""
    trace.send("first")
    (kept,) = (path for path in trace.store.glob("*/*") if path.name != "study.json")
    with kept.open("r+b") as copy:
        copy.write(b"damaged")
    trace.log()
    trace.send("second")


def _removed_from_the_store(trace: _Trace) -> None:
    """Remove the copy, as another send does past the limit: the file is sent, and kept again."""
    trace.send("first")
    shutil.rmtree(trace.store)
    trace.log()
    trace.send("second")


def _shared_with_a_study_removed(trace: _Trace) -> None:
    """Remove the study of the first run: the second's keeps the input that both have."""
    trace.send("first")
    trace.send("second")
    first = LocalPath(str(trace.studies["first"]))
    kept = trace.provider.kept_inputs()
    trace.provider.remove_kept_inputs(study for study in kept if study.folder == first)
    trace.log()


def _cut_while_the_machine_copies(trace: _Trace) -> None:
    """Lose the answer of the copy: the next try gets a folder of its own."""
    trace.send("first")
    trace.transport.cut = True
    trace.send("second")
    trace.send("second")


def _taken_late(trace: _Trace) -> None:
    """Start the first try's copy once the second has its input, and the store no longer has it."""
    trace.send("first")
    trace.transport.late = True
    trace.send("second")
    trace.send("second")
    shutil.rmtree(trace.store)
    trace.log()
    trace.transport.start_the_held()
    trace.log()


def record(folder: Path) -> list[Path]:
    """Write each trace in `folder`, and return their files."""
    files = []
    for steps in (
        _known_to_the_machine,
        _edited_between_two_runs,
        _edited_before_its_send,
        _damaged_on_the_disk,
        _removed_from_the_store,
        _shared_with_a_study_removed,
        _cut_while_the_machine_copies,
        _taken_late,
    ):
        name = steps.__name__.strip("_")
        with own_home(folder / name) as home:
            trace = _Trace(home)
            steps(trace)
        file = folder / f"{name}.jsonl"
        file.write_text("".join(json.dumps(line) + "\n" for line in trace.lines), "utf-8")
        files.append(file)
    return files
