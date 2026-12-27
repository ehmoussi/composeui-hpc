"""The runs that ``specs/`` records as traces of its Windows specs, on the fake Windows."""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Optional

from composeui_hpc.runner.model import (
    Attempt,
    Command,
    Environment,
    Local,
    LocalPath,
    Machine,
    Resources,
    RunRequest,
)
from composeui_hpc.runner.windows.provider import WindowsProvider

if TYPE_CHECKING:
    from pathlib import Path

    from tests.windows.fake import FakeSystem

#: the command: it notes each Ctrl+Break, and ends once the file ``end`` gives its exit code, or
#: once the run folder is gone. The file ``command`` says that it computes
COMMAND = """trap 'echo BREAK >> ../breaks' TERM
touch ../command
while [ -e ../request.json ] && [ ! -e ../end ]; do sleep 0.02; done
exit "$(cat ../end)\""""

#: the same, which leaves a process that ignores Ctrl+Break
LEAVES = f"""(trap '' TERM; while [ -e ../request.json ]; do sleep 0.05; done) &
{COMMAND}"""


def traced_provider(home: Path, system: FakeSystem, *, cancel_grace: float = 30) -> WindowsProvider:
    """Return the provider of a computer whose runs go in ``home``."""
    machine = Machine(
        name="computer",
        kind=Local(),
        workspace=PurePosixPath(home / "workspace"),
        tmpdir=PurePosixPath(home),
        environments=(Environment(name="any", path=PurePosixPath("/usr")),),
    )
    return WindowsProvider(machine, system, computer="desk", cancel_grace=cancel_grace)


def attempt_of_shell(
    provider: WindowsProvider, run_id: str, command: str = COMMAND, limit_s: Optional[int] = None
) -> Attempt:
    """Return an attempt that runs ``command`` with ``sh``."""
    request = RunRequest(
        machine="computer",
        environment="any",
        command=Command("sh", ("-c", command)),
        input_folder=LocalPath("/home/user/case"),
        resources=Resources(time_limit_s=limit_s),
    )
    return Attempt(run_id, 1, request, provider.machine.workspace / run_id)
