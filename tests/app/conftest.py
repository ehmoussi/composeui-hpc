"""The run records of a test, in a file of its own."""

from __future__ import annotations

from typing import TYPE_CHECKING, Callable

import pytest
from composeui.core.sqlitemodel import DatabaseModel, shared

from composeui_hpc.app import RunRecords

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from composeui_hpc.app import RunRecordTable


@pytest.fixture
def new_records(tmp_path: Path) -> Iterator[Callable[[], RunRecordTable]]:
    """Open the records of one file, once per call, as each start of the app does."""

    class Model(DatabaseModel):
        runs = shared(RunRecords, location=tmp_path / "runs.sqlite")

    models: list[Model] = []

    def open_records() -> RunRecordTable:
        model = Model()
        models.append(model)
        return model.runs.records

    yield open_records
    for model in models:
        model.close()


@pytest.fixture
def records(new_records: Callable[[], RunRecordTable]) -> RunRecordTable:
    """Open the records once."""
    return new_records()
