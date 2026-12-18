"""What an app gives Test connection: its version probe, its checks, whether it caps memory."""

from __future__ import annotations

from typing import TYPE_CHECKING, Optional, Protocol

import attrs

from composeui_hpc.runner.model import Command

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from typing_extensions import Self

    from composeui_hpc.runner.model import Environment, Machine


# a `__dict__` for what it remembers: a str subclass can't have non-empty `__slots__`
class Message(str):  # noqa: SLOT000
    """A text with its values in it, which remembers both, so that a view can translate it.

    ``Message("{name} has {count} cores.", name="server", count=8)`` is the text "server has 8
    cores.". An app's catalog holds the template, ``"{name} has {count} cores."``. A value
    that is a ``Message`` is translated too. Without values, the template is the text as it is.
    """

    template: str
    values: Mapping[str, object]

    def __new__(cls, template: str, /, **values: object) -> Self:
        """Put ``values`` in ``template``, as ``str.format`` does."""
        self = super().__new__(cls, template.format(**values) if values else template)
        self.template = template
        self.values = values
        return self


@attrs.frozen
class HelpLine:
    """One line of the help shown for a failed check: a text, or a command to copy.

    A view translates the text, never a command. Give a text with values as a ``Message``.
    """

    text: str
    is_command: bool = False


@attrs.frozen
class ExtraCheck:
    """A check of the app, such as "the solver's program exists".

    It passes when ``command`` exits with 0. With ``environment``, the command runs after that
    environment's setup, with its ``bin`` first on ``PATH``, and Test connection runs it with
    that environment: when the version probe fails, the check runs first, and its failure
    shows its own help. ``help`` is shown when it fails. A view translates ``name`` and
    ``help``: give a text with values, such as the environment's name, as a ``Message``.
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

    @property
    def caps_memory(self) -> bool:
        """Say whether the app's runs can ask for a memory cap.

        With ``False``, Test connection skips the ``memory_cap`` step: its warning concerns
        only the runs that give ``Resources.memory_mb``. A class attribute gives it, such as
        ``caps_memory = False``.
        """
        ...
