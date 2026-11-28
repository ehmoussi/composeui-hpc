"""Run IDs read as the time a run started, sort in that order, and stay apart in one second."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import pytest

from composeui_hpc.runner.model import new_run_id

STARTED = datetime(2026, 11, 28, 14, 25, 1, tzinfo=timezone.utc)


def test_a_run_id_starts_with_the_utc_time() -> None:
    """The prefix is the UTC time, even for a time from another zone."""
    paris_winter = timezone(timedelta(hours=1))

    run_id = new_run_id(datetime(2026, 11, 28, 15, 25, 1, tzinfo=paris_winter))

    assert re.fullmatch(r"20261128-142501-[0-9a-f]{8}", run_id)


def test_a_later_run_id_sorts_after_an_earlier_one() -> None:
    """IDs one second apart sort in time order, whatever their random parts."""
    earlier = [new_run_id(STARTED) for _ in range(20)]
    later = [new_run_id(STARTED + timedelta(seconds=1)) for _ in range(20)]

    assert max(earlier) < min(later)


def test_run_ids_made_in_the_same_second_differ() -> None:
    """The random part keeps runs started in the same second apart."""
    assert len({new_run_id(STARTED) for _ in range(3)}) > 1


def test_a_naive_time_is_refused_for_a_run_id() -> None:
    """A time without a timezone gives no UTC prefix, so it is refused."""
    with pytest.raises(ValueError, match="timezone"):
        new_run_id(datetime(2026, 11, 28, 14, 25, 1))  # noqa: DTZ001 (the refused input)
