"""The transport of the ``local`` machine: each command runs as a process on this computer."""

from __future__ import annotations

from typing import TYPE_CHECKING, Optional

from typing_extensions import override

from composeui_hpc.runner.transport.base import Completed
from composeui_hpc.runner.transport.process import ProcessTransport

if TYPE_CHECKING:
    from collections.abc import Sequence


_NOT_FOUND = 127
_CANNOT_RUN = 126


class LocalTransport(ProcessTransport):
    """Runs each command on this computer, from its argv, without a shell."""

    @override
    def _argv(self, command: Sequence[str]) -> list[str]:
        if not command:
            msg = "A command needs at least a program"
            raise ValueError(msg)
        return list(command)

    @override
    def run(
        self, command: Sequence[str], *, timeout: float, stdin: Optional[bytes] = None
    ) -> Completed:
        try:
            return super().run(command, timeout=timeout, stdin=stdin)
        except OSError as error:
            # a program that can't start is the command's failure, as a shell reports it: 127
            # when it isn't found, 126 when it can't be run
            code = _NOT_FOUND if isinstance(error, FileNotFoundError) else _CANNOT_RUN
            return Completed(
                argv=tuple(command),
                returncode=code,
                stdout=b"",
                stderr=f"{command[0]}: {error.strerror}\n".encode(),
                duration=0.0,
            )
