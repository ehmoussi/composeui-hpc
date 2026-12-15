"""The text of the tables' rows, in the app's language.

ComposeUI translates the text that a view's field holds, but not the text inside a row.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, TypeVar

import attrs
from composeui.core.translation import TranslatedText
from composeui.core.view import Column, ListSource
from typing_extensions import override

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
