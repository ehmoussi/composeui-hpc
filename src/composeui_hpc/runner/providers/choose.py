"""The provider of a machine, chosen from its settings and from this computer's system."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING, Callable, Optional

from composeui_hpc.runner.machines import transport_for
from composeui_hpc.runner.model import Local, Slurm
from composeui_hpc.runner.providers.plain import CANCEL_GRACE_S, PlainProvider, utc_now
from composeui_hpc.runner.providers.slurm import SlurmProvider

if TYPE_CHECKING:
    from datetime import datetime

    from composeui_hpc.runner.model import Machine
    from composeui_hpc.runner.providers.base import Provider


def provider_for(  # noqa: PLR0913 (each setting is a keyword argument with a default)
    machine: Machine,
    *,
    computer: Optional[str] = None,
    app: Optional[str] = None,
    timeout: float = 30,
    cancel_grace: float = CANCEL_GRACE_S,
    clock: Callable[[], datetime] = utc_now,
) -> Provider:
    """Return the provider that runs on ``machine``, with the transport that reaches it.

    This computer runs its own runs under Windows too, without a transport: a process that outlives
    the app watches each of them.

    The settings are those of ``PlainProvider``, except ``windows``. Raise
    ``MachinesError`` for a machine that this version can't reach, as ``transport_for`` does.
    """
    if sys.platform == "win32" and isinstance(machine.kind, Local):  # pragma: no cover (on Windows)
        # only here: its modules import those of this package
        from composeui_hpc.runner.windows.provider import WindowsProvider  # noqa: PLC0415
        from composeui_hpc.runner.windows.system import this_system  # noqa: PLC0415

        return WindowsProvider(
            machine,
            this_system(),
            computer=computer,
            app=app,
            timeout=timeout,
            cancel_grace=cancel_grace,
            clock=clock,
        )
    provider = SlurmProvider if isinstance(machine.kind, Slurm) else PlainProvider
    return provider(
        machine,
        transport_for(machine),
        computer=computer,
        app=app,
        timeout=timeout,
        cancel_grace=cancel_grace,
        clock=clock,
    )
