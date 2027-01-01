"""The texts that several views share: the rows of the tables, and why ``ssh`` failed.

ComposeUI translates the text that a view's field holds, but not the text inside a row.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Optional, TypeVar

import attrs
from composeui.core.translation import TranslatedText
from composeui.core.view import Column, ListSource, T
from typing_extensions import assert_never, override

from composeui_hpc.runner.transport.errors import SSHErrorKind

if TYPE_CHECKING:
    from collections.abc import Callable, Hashable, Iterable, Sequence

    from attrs import AttrsInstance

RowT = TypeVar("RowT", bound="AttrsInstance")


def text_column(field: str, header: str) -> Column:
    """Return the column of a ``RecordTableView`` whose text follows the language."""
    # ComposeUI translates what a column's text returns, and not a field shown alone
    return Column(field, header, text=lambda text: text)


class RowSource(ListSource[RowT]):
    """The rows of a ``SourceTableView``, whose text ``show`` translates.

    The table of a source doesn't follow the language: its view calls ``show`` again when the
    language changes.
    """

    def show(self, rows: Iterable[RowT], translate: Callable[[str], str]) -> None:
        """Show ``rows``, their text translated with ``translate``, a view's ``tr``."""
        self.records = [_translated(row, translate) for row in rows]

    @override
    def cells(self, ids: Sequence[Hashable], columns: Sequence[str]) -> dict[Hashable, list[Any]]:
        """Return the cells, their text as plain ``str``."""
        # the table keeps the cells that it read. When the language changes, ComposeUI
        # translates those it can and breaks what keeps them: on Qt, the next paint crashes
        return {
            row_id: [str(cell) if isinstance(cell, TranslatedText) else cell for cell in cells]
            for row_id, cells in super().cells(ids, columns).items()
        }


def _translated(row: RowT, translate: Callable[[str], str]) -> RowT:
    values = {field.name: getattr(row, field.name) for field in attrs.fields(type(row))}
    texts = {
        name: value.translated(translate)
        for name, value in values.items()
        if isinstance(value, TranslatedText)
    }
    # mypy reads a direct call of ``evolve``, and refuses a type variable there
    evolve: Callable[..., RowT] = attrs.evolve
    return evolve(row, **texts)


# one branch per kind, so that mypy refuses a new kind without its text
def ssh_failure_label(kind: SSHErrorKind) -> str:  # noqa: C901, PLR0911
    """Return why ``ssh`` failed, in a few words, such as "it didn't answer".

    ``kind`` is that of a ``ConnectionFailedError``. The text follows the language of the view
    that keeps it. Test connection tells what to do.
    """
    if kind is SSHErrorKind.login_refused:
        return T("the login was refused")
    if kind is SSHErrorKind.login_needed:
        return T("it needs you to log in")
    if kind is SSHErrorKind.key_locked:
        return T("the key is locked")
    if kind is SSHErrorKind.key_permissions:
        return T("the key file is open to others")
    if kind is SSHErrorKind.host_unknown:
        return T("the host is unknown")
    if kind is SSHErrorKind.host_changed:
        return T("the host's key changed")
    if kind is SSHErrorKind.name_not_found:
        return T("its name wasn't found")
    if kind is SSHErrorKind.timeout:
        return T("it didn't answer")
    if kind is SSHErrorKind.refused:
        return T("it refused the connection")
    if kind is SSHErrorKind.connection_lost:
        return T("the connection was lost")
    if kind is SSHErrorKind.unknown:
        return T("ssh failed")
    assert_never(kind)


# one branch per kind, so that mypy refuses a new kind without its answer
def login_invitation(kind: SSHErrorKind) -> Optional[str]:
    """Return what to click when the user has only to log in: nothing is broken.

    Return ``None`` for a failure that a login doesn't solve, or whose own help says more. The text
    is a template: give it the machine's ``name``.
    """
    if kind is SSHErrorKind.host_unknown:
        return T(
            "This computer has never connected to {name}. Click “Log in…” to check its "
            "fingerprint and log in."
        )
    if kind is SSHErrorKind.login_refused:
        return T(
            "{name} accepts none of your keys. Click “Log in…” to use your password, or "
            "“Install my key…” to log in without it from then on."
        )
    if kind is SSHErrorKind.login_needed:
        return T("No connection to {name} is open. Click “Log in…”.")
    if (
        kind is SSHErrorKind.key_locked
        or kind is SSHErrorKind.key_permissions
        or kind is SSHErrorKind.host_changed
        or kind is SSHErrorKind.name_not_found
        or kind is SSHErrorKind.timeout
        or kind is SSHErrorKind.refused
        or kind is SSHErrorKind.connection_lost
        or kind is SSHErrorKind.unknown
    ):
        return None
    assert_never(kind)
