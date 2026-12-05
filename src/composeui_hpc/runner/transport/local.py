"""The transport of the ``local`` machine: each command runs as a process on this computer."""

from __future__ import annotations

from typing import TYPE_CHECKING

from typing_extensions import override

from composeui_hpc.runner.transport.process import ProcessTransport

if TYPE_CHECKING:
    from collections.abc import Sequence


class LocalTransport(ProcessTransport):
    """Runs each command on this computer, from its argv, without a shell."""

    @override
    def _argv(self, command: Sequence[str]) -> list[str]:
        if not command:
            msg = "A command needs at least a program"
            raise ValueError(msg)
        return list(command)
