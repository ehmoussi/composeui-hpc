"""Run IDs start with their label, then sort by start time; unfit labels and resources are refused.

Resources that a machine can't apply are refused, not dropped.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from pathlib import PurePosixPath
from typing import Any, Callable

import pytest

from composeui_hpc.runner.model import (
    SSH,
    WSL,
    AllCores,
    Command,
    EarlierInput,
    Local,
    LocalPath,
    Resources,
    RunRequest,
    Slurm,
    UnsupportedResourcesError,
    new_run_id,
)

STARTED = datetime(2026, 11, 28, 14, 25, 1, tzinfo=timezone.utc)


def test_a_run_id_starts_with_the_utc_time() -> None:
    """The prefix is the UTC time, even for a time from another zone."""
    paris_winter = timezone(timedelta(hours=1))

    run_id = new_run_id(datetime(2026, 11, 28, 15, 25, 1, tzinfo=paris_winter))

    assert re.fullmatch(r"20261128-142501-[0-9a-f]{8}", run_id)


def test_a_label_starts_the_run_id() -> None:
    """The app's label, such as the study's name, then the time and the random part."""
    assert re.fullmatch(r"beam\.v2-20261128-142501-[0-9a-f]{8}", new_run_id(STARTED, "beam.v2"))


@pytest.mark.parametrize("label", ["beam", "Beam_2.v-3", "a" * 32, "9"])
def test_a_label_of_letters_digits_and_marks_is_kept(label: str) -> None:
    """Letters, digits, ``_``, ``.`` and ``-``, from a letter or a digit, at most 32."""
    assert _request(label).label == label


@pytest.mark.parametrize(
    ("label", "message"),
    [
        ("", "from a letter or a digit"),
        ("-a", "from a letter or a digit"),  # read as an option in a command
        (".a", "from a letter or a digit"),  # a hidden folder
        ("a b", "letters, digits"),
        ("a/b", "letters, digits"),
        ("a\n", "letters, digits"),
        ("a" * 33, "at most 32"),
        ("CON", "Windows keeps the name CON"),
        ("con.study", "Windows keeps the name con"),
        ("lpt1.x", "Windows keeps the name lpt1"),
    ],
)
def test_a_label_unfit_for_a_folder_s_name_is_refused(label: str, message: str) -> None:
    """The run's ID names its folder and its systemd unit, on Linux and on Windows."""
    with pytest.raises(ValueError, match=message):
        _request(label)


@pytest.mark.parametrize(
    ("folder", "path", "message"),
    [
        ("w/run-1", "results/base", "an absolute path"),
        ("/w/..", "results/base", "an absolute path"),
        ("/w/../run-1", "results/base", "an absolute path"),
        ("/", "results/base", "an absolute path"),
        ("/w/.run-1", "results/base", "an absolute path"),  # a removal's hidden folder
        ("/w/run 1", "results/base", "an absolute path"),
        ("/w/run-1", "/results/base", "relative to its working folder"),
        ("/w/run-1", ".", "relative to its working folder"),
        ("/w/run-1", "../run-2/results", "relative to its working folder"),
        ("/w/run-1", "results\\base", "uses / between its parts"),
        ("/w/run-1", "D:base", "uses / between its parts"),
    ],
)
def test_an_input_from_an_earlier_run_that_can_t_name_its_files_is_refused(
    folder: str, path: str, message: str
) -> None:
    """The run folder is absolute and named as a run's ID; the path stays inside its ``run/``."""
    with pytest.raises(ValueError, match=message):
        EarlierInput(PurePosixPath(folder), PurePosixPath(path))


def test_an_earlier_run_of_this_computer_on_windows_keeps_its_drive() -> None:
    """Its folder is absolute there; ``C:runs`` is not, even on Windows."""
    path = PurePosixPath("results")
    folder = PurePosixPath("C:/Users/me/workspace/run-1")

    assert EarlierInput(folder, path).folder == folder
    with pytest.raises(ValueError, match="an absolute path"):
        EarlierInput(PurePosixPath("C:runs/run-1"), path)


def test_a_path_of_an_earlier_run_inside_another_of_the_same_run_is_refused() -> None:
    """It would be copied twice; the same path twice, or of another run, is fine."""
    base = EarlierInput(PurePosixPath("/w/run-1"), PurePosixPath("results/base"))
    inside = EarlierInput(PurePosixPath("/w/run-1"), PurePosixPath("results/base/glob.1"))
    other = EarlierInput(PurePosixPath("/w/run-2"), PurePosixPath("results/base/glob.1"))

    with pytest.raises(ValueError, match=r"glob\.1 of the earlier run run-1 is inside"):
        _earlier(base, inside)
    with pytest.raises(ValueError, match="is inside results/base"):
        _earlier(inside, base)
    assert _earlier(base, base, other).earlier_inputs == (base, base, other)


def test_two_earlier_run_folders_of_one_name_are_refused() -> None:
    """Their copies would go to one place, ``earlier/<name>/``."""
    one = EarlierInput(PurePosixPath("/a/run-1"), PurePosixPath("results/base"))
    other = EarlierInput(PurePosixPath("/b/run-1"), PurePosixPath("mesh.med"))

    with pytest.raises(ValueError, match="Two earlier runs have the name run-1"):
        _earlier(one, other)


def _earlier(*inputs: EarlierInput) -> RunRequest:
    return RunRequest(
        machine="server",
        environment="dev",
        command=Command("python3"),
        input_folder=LocalPath("/home/me/case"),
        earlier_inputs=inputs,
    )


def _request(label: str) -> RunRequest:
    return RunRequest(
        machine="server",
        environment="dev",
        command=Command("python3"),
        input_folder=LocalPath("/home/me/case"),
        label=label,
    )


def test_a_later_run_id_sorts_after_an_earlier_one() -> None:
    """IDs one second apart sort in time order, whatever their random parts."""
    earlier = [new_run_id(STARTED) for _ in range(20)]
    later = [new_run_id(STARTED + timedelta(seconds=1)) for _ in range(20)]

    assert max(earlier) < min(later)


def test_run_ids_made_in_the_same_second_differ() -> None:
    """The random part keeps runs started in the same second apart.

    With 8 random hex digits, two of 20 IDs collide about once in 20 million runs.
    """
    assert len({new_run_id(STARTED) for _ in range(20)}) == 20


def test_a_naive_time_is_refused_for_a_run_id() -> None:
    """A time without a timezone gives no UTC prefix, so it is refused."""
    with pytest.raises(ValueError, match="timezone"):
        new_run_id(datetime(2026, 11, 28, 14, 25, 1))  # noqa: DTZ001 (the refused input)


def test_resources_set_but_not_supported_are_all_refused() -> None:
    """Every field set but not supported is named, not only the first one found."""
    resources = Resources(threads=4, memory_mb=8000, time_limit_s=3600)

    with pytest.raises(UnsupportedResourcesError, match="memory_mb, time_limit_s") as caught:
        resources.check({"threads"})

    assert caught.value.fields == ("memory_mb", "time_limit_s")


@pytest.mark.parametrize(
    ("resources", "supported"),
    [
        (Resources(threads=4), {"threads"}),
        (Resources(threads=1, ranks=0), set[str]()),
        (
            Resources(
                threads=4,
                ranks=2,
                memory_mb=8000,
                time_limit_s=3600,
                allowed_cores=tuple(range(8)),
            ),
            {"threads", "ranks", "memory_mb", "time_limit_s", "allowed_cores"},
        ),
    ],
    ids=["unsupported-left-unset", "defaults-given-explicitly", "all-supported"],
)
def test_resources_that_the_machine_can_apply_pass_the_check(
    resources: Resources,
    supported: set[str],
) -> None:
    """A field passes when it is supported, or when it keeps its default and asks nothing."""
    resources.check(supported)


@pytest.mark.parametrize(
    ("threads", "allowed", "error", "message"),
    [
        (1, (), ValueError, "takes 1 cores, and only 0 are allowed"),
        (4, (0, 1, 2), ValueError, "takes 4 cores, and only 3 are allowed"),
        (1, (-1, 0), ValueError, "Core -1 of the allowed cores is negative"),
        (1, (0, 65536), ValueError, "Core 65536 of the allowed cores is above 65535"),
        (1, (3, 2), ValueError, "in increasing order, each once"),
        (1, (2, 2), ValueError, "in increasing order, each once"),
        (1, [0, 1], TypeError, "a tuple of core numbers, or None"),
        (1, (True,), TypeError, "a tuple of core numbers, or None"),
    ],
    ids=["none", "too-few", "negative", "too-high", "reversed", "twice", "list", "bool"],
)
def test_allowed_cores_that_the_booking_couldn_t_choose_among_are_refused(
    threads: int,
    allowed: Any,  # noqa: ANN401 (a value of any type, as a script may give)
    error: type[Exception],
    message: str,
) -> None:
    """Fewer than the run takes would wait forever; a list out of order would compare unequal.

    A script that mypy doesn't check learns it at once, not at the booking after the send.
    """
    with pytest.raises(error, match=message):
        Resources(threads=threads, allowed_cores=allowed)


def _local(cores: Any) -> object:  # noqa: ANN401 (a value of any type, as a script may give)
    return Local(cores=cores)


def _ssh(cores: Any) -> object:  # noqa: ANN401 (a value of any type, as a script may give)
    return SSH(address="server", cores=cores)


def _wsl(cores: Any) -> object:  # noqa: ANN401 (a value of any type, as a script may give)
    return WSL(address="Ubuntu", cores=cores)


@pytest.mark.parametrize("make", [_local, _ssh, _wsl], ids=["local", "ssh", "wsl"])
@pytest.mark.parametrize(
    "cores",
    [AllCores, [0, 1], (0, "1"), (True,), None],
    ids=["the-enum-class", "list", "text-in-tuple", "bool-in-tuple", "none"],
)
def test_cores_that_are_neither_a_core_list_nor_all_cores_are_refused(
    make: Callable[[Any], object], cores: object
) -> None:
    """A script that mypy doesn't check learns it at once, not at the booking after the send.

    ``AllCores``, the class, in place of ``ALL_CORES`` is the mistake that a script made.
    """
    with pytest.raises(TypeError, match=r"a tuple of core numbers, or ALL_CORES, not"):
        make(cores)


@pytest.mark.parametrize("value", ["", "two words", "a#b", 'a"b', "a\nb"])
def test_a_slurm_setting_that_would_change_its_line_is_refused(value: str) -> None:
    """``sbatch`` cuts a line of the script at a space or a ``#``, and reads quotes."""
    with pytest.raises(ValueError, match="partition of a SLURM machine"):
        Slurm(address="login", partition=value)


@pytest.mark.parametrize(
    ("option", "message"),
    [
        ("-N2", "one long option"),
        ("--gres gpu:1", "one long option"),
        ("--comment=a b", "one long option"),
        ("--job-name=mine", "sets this option of sbatch itself"),
        ("--array=1-3", "sets this option of sbatch itself"),
        # sbatch takes the start of a name for the whole name
        ("--outp=x", "sets this option of sbatch itself"),
    ],
)
def test_an_option_that_isn_t_the_machine_s_to_set_is_refused(option: str, message: str) -> None:
    """It would hide the run's job, or make several of it."""
    with pytest.raises(ValueError, match=message):
        Slurm(address="login", options=("--gres=gpu:1", option))
