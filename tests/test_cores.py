"""Core lists in taskset syntax read as the cores they name, and are written back the same."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from composeui_hpc.runner.cores import CoreListError, format_cores, parse_cores

if TYPE_CHECKING:
    from random import Random


@given(st.sets(st.integers(min_value=0, max_value=70), min_size=1))
@example({0})
@example({0, 2})
@example({3, 4})
def test_written_cores_read_back_as_the_same_cores(cores: set[int]) -> None:
    """Any set of cores, written as a core list, reads back as those cores in order."""
    assert parse_cores(format_cores(cores)) == tuple(sorted(cores))


@given(
    st.lists(
        st.tuples(st.integers(min_value=0, max_value=60), st.integers(min_value=0, max_value=5)),
        min_size=1,
        max_size=6,
    ),
    st.randoms(use_true_random=False),
)
def test_a_core_list_reads_as_the_union_of_its_ranges(
    ranges: list[tuple[int, int]],
    random: Random,
) -> None:
    """Separate ranges, written in any order, read as all their cores, or as a core listed twice.

    The expected cores come from the ranges themselves, not from the code under test.
    """
    items = [str(first) if length == 0 else f"{first}-{first + length}" for first, length in ranges]
    random.shuffle(items)
    named = [core for first, length in ranges for core in range(first, first + length + 1)]
    text = ",".join(items)

    if len(set(named)) < len(named):
        with pytest.raises(CoreListError, match="listed twice"):
            parse_cores(text)
    else:
        assert parse_cores(text) == tuple(sorted(named))


@pytest.mark.parametrize(
    ("text", "cores"),
    [
        ("0-7,32-39", (*range(8), *range(32, 40))),
        (" 3 ", (3,)),
        ("8-11, 0-3", (0, 1, 2, 3, 8, 9, 10, 11)),
        ("5-5", (5,)),
        ("007", (7,)),
    ],
    ids=["two-ranges", "spaces", "out-of-order", "one-core-range", "leading-zeros"],
)
def test_a_core_list_is_read(text: str, cores: tuple[int, ...]) -> None:
    """Hand-written lists read as their cores, in increasing order."""
    assert parse_cores(text) == cores


@pytest.mark.parametrize(
    ("cores", "text"),
    [
        ((0, 1, 2, 3, 32, 33), "0-3,32-33"),
        ((5,), "5"),
        ((9, 2, 3, 4), "2-4,9"),
    ],
    ids=["ranges", "one-core", "unsorted"],
)
def test_cores_are_written_with_ranges(cores: tuple[int, ...], text: str) -> None:
    """Consecutive cores are written as a range, the others one by one, in increasing order."""
    assert format_cores(cores) == text


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("", "empty"),
        ("  ", "empty"),
        ("0,,1", "not a core"),
        ("1,", "not a core"),
        ("a", "not a core"),
        ("-1", "not a core"),
        ("0-7:2", "not a core"),
        ("7-3", "reversed: write 3-7"),
        ("0-3,2", "Core 2 is listed twice"),
        ("0-3,3-5", "Core 3 is listed twice"),
        ("0-70000", "above 65535"),
    ],
    ids=[
        "empty",
        "blank",
        "empty-item",
        "trailing-comma",
        "letter",
        "negative",
        "stride",
        "reversed",
        "inside-a-range",
        "ranges-overlap",
        "too-high",
    ],
)
def test_a_wrong_core_list_is_refused_with_its_reason(text: str, message: str) -> None:
    """A list that can't be read raises ``CoreListError``, which says what is wrong."""
    with pytest.raises(CoreListError, match=message):
        parse_cores(text)


@pytest.mark.parametrize(
    ("cores", "message"),
    [((), "no cores"), ((3, -1), "Core -1 is negative"), ((1, 2, 1), "Core 1 is given twice")],
    ids=["none", "negative", "twice"],
)
def test_cores_that_cant_be_written_are_refused(cores: tuple[int, ...], message: str) -> None:
    """No cores, a negative core or a repeated one raises ``CoreListError``."""
    with pytest.raises(CoreListError, match=message):
        format_cores(cores)
