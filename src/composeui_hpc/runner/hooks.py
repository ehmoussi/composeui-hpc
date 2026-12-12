"""What an app gives Test connection: its version probe and its own checks (ROADMAP §3)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Optional, Protocol

import attrs

from composeui_hpc.runner.model import Command

if TYPE_CHECKING:
    from collections.abc import Sequence

    from composeui_hpc.runner.model import Environment, Machine


@attrs.frozen
class HelpLine:
    """One line of the help shown for a failed check: a text, or a command to copy."""

    text: str
    is_command: bool = False


@attrs.frozen
class ExtraCheck:
    """A check of the app, such as "the solver's program exists".

    It passes when ``command`` exits with 0. With ``environment``, the command runs after that
    environment's setup, with its ``bin`` first on ``PATH``, and Test connection runs it with
    that environment: when the version probe fails, the check runs first, and its failure
    shows its own help. ``help`` is shown when it fails.
    """

    name: str
    command: Command
    environment: Optional[str] = None
    help: tuple[HelpLine, ...] = ()


class CheckHooks(Protocol):
    """The app's part of Test connection. The library never names a solver."""

    def version_probe(self, environment: Environment) -> Optional[Command]:
        """Return the command that prints the solver's version in ``environment``, or ``None``."""
        ...

    def extra_checks(self, machine: Machine) -> Sequence[ExtraCheck]:
        """Return the app's own checks of ``machine``, run after the environments."""
        ...
