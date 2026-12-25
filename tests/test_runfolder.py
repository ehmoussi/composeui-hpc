"""The run folder: ``run.sh`` as text and as it runs, ``request.json``, the folder's creation."""

from __future__ import annotations

import io
import json
import os
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import time
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Optional

import attrs
import pytest

from composeui_hpc.runner import runfolder
from composeui_hpc.runner.model import (
    Attempt,
    Command,
    EarlierInput,
    Environment,
    InputPaths,
    LocalPath,
    Resources,
    RunRequest,
)
from composeui_hpc.runner.runfolder import (
    EXIT_NO_RUN_FOLDER,
    EXIT_SETUP,
    REQUEST_FORMAT,
    RequestFile,
    RunFolderError,
    RunFolderExistsError,
    create_run_folder,
    run_script,
)
from composeui_hpc.runner.serialization import NewerFormatError, from_versioned_json
from composeui_hpc.runner.transport import LocalTransport
from tests.conftest import MAIN_THREAD_ENDED, posix_only, remote_path

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

    from composeui_hpc.runner.transport import Completed, Transport

RUN_ID = "20261128-142501-3f9a2c7e"
FOLDER = PurePosixPath(f"/scratch/user/my-app/{RUN_ID}")
DEV = Environment(
    name="dev", path=PurePosixPath("/opt/solver/18.1.0"), setup=("module load openmpi/4.1",)
)

TMPDIR = PurePosixPath("/local/tmp")
NO_LIMITS = Resources()


def _request_file(
    folder: PurePosixPath,
    command: Command,
    resources: Resources = NO_LIMITS,
) -> RequestFile:
    request = RunRequest(
        machine="server",
        environment="dev",
        command=command,
        input_folder=LocalPath("/home/user/case"),
        resources=resources,
    )
    attempt = Attempt(run_id=RUN_ID, number=1, request=request, folder=folder)
    return RequestFile(attempt=attempt, computer="laptop")


SOLVER = Command("python3", ("solver.py", "case one.json"))
CAPPED = Resources(threads=4, memory_mb=8192, time_limit_s=3600)


def test_run_sh_matches_its_snapshot() -> None:
    """The wrapper with each cap: a change to it shows here first.

    The lines of a memory cgroup and of the earlier runs' inputs aren't in it: tests run them.
    """
    script = run_script(_request_file(FOLDER, SOLVER, CAPPED), DEV, TMPDIR)

    assert (
        script
        == f"""#!/bin/sh
# composeui-hpc wrapper, format 1
umask 077
chpc_dir={FOLDER}
chpc_put() {{ echo "$2" > "$chpc_dir/$1.tmp" && mv -f "$chpc_dir/$1.tmp" "$chpc_dir/$1"; }}
chpc_lives() {{
  chpc_stat=; {{ read -r chpc_stat < "/proc/$1/stat"; }} 2>/dev/null
  case ${{chpc_stat##*) }} in
    ''|X*) return 1 ;;
    Z*) set -- ${{chpc_stat##*) }}; [ "${{18}}" -gt 1 ] ;;
  esac
}}
chpc_left() {{
  chpc_pids=; chpc_count=0
  for chpc_p in $(pgrep -s "$$"); do
    if [ "$chpc_p" != "$$" ] && chpc_lives "$chpc_p"; then
      chpc_pids="$chpc_pids $chpc_p"; chpc_count=$((chpc_count + 1))
    fi
  done
  [ -n "$chpc_pids" ]
}}
chpc_end_left() {{
  chpc_n=0
  while chpc_left && [ "$chpc_n" -lt 10 ]; do chpc_n=$((chpc_n + 1)); sleep 0.1; done
  [ -n "$chpc_pids" ] || return 0
  [ "$chpc_count" -eq 1 ] && chpc_what="1 process" || chpc_what="$chpc_count processes"
  echo "The run left $chpc_what in the background: ended with it, to free its cores."
  for chpc_p in $chpc_pids; do
    chpc_lives "$chpc_p" || continue
    chpc_group=${{chpc_stat##*) }}; chpc_group=${{chpc_group#* * }}; chpc_group=${{chpc_group%% *}}
    [ "$chpc_group" = "$2" ] || kill -TERM "$chpc_p" 2>/dev/null || :
  done
  while chpc_left && [ "$chpc_n" -lt "$1" ]; do chpc_n=$((chpc_n + 1)); sleep 0.1; done
  while [ -n "$chpc_pids" ] && [ "$chpc_n" -lt $(($1 + 50)) ]; do
    kill -KILL $chpc_pids 2>/dev/null || :
    chpc_n=$((chpc_n + 1)); sleep 0.1; chpc_left || :
  done
  return 0
}}
chpc_at_limit() {{
  [ -n "$chpc_limit_at" ] && [ "$(cut -d. -f1 /proc/uptime)" -ge "$chpc_limit_at" ]
}}
chpc_finish() {{
  [ -z "$chpc_cancel" ] || chpc_put canceled 1
  chpc_put command_ended "$1"
  if [ -n "$chpc_cancel" ] || {{ [ "$1" -eq 124 ] && chpc_at_limit; }}; then
    chpc_end_left 300 "$chpc_child"
  else
    chpc_end_left 50 ""
  fi
  chpc_put exit_code "$1"; chpc_put state ended
}}
chpc_setup_ended() {{
  [ -n "$chpc_setup" ] || return 0
  set +eu; unset IFS
  echo "The environment's setup lines ended the run (exit code $1): the command never started."
  [ ! -e "$chpc_dir/cancel_requested" ] || chpc_cancel=1
  chpc_finish 92
}}
chpc_sync() {{
  sync -d "$@" 2>/dev/null || python3 -c 'import os, sys
[os.fsync(os.open(path, os.O_RDONLY)) for path in sys.argv[1:]]' "$@" 2>/dev/null
}}
chpc_cancel=
chpc_child=
chpc_ended=
chpc_limit_at=
chpc_on_signal() {{
  [ -n "$chpc_child" ] || [ -e "$chpc_dir/pid" ] || exit 1
  touch "$chpc_dir/cancel_requested"
  [ -z "$chpc_ended" ] || return 0
  if [ -z "$chpc_child" ]; then chpc_cancel=1
  elif chpc_at_limit; then :
  elif kill -TERM "$chpc_child" 2>/dev/null; then chpc_cancel=1
  fi
}}
trap chpc_on_signal TERM INT HUP
chpc_wait() {{
  wait "$chpc_child"; chpc_code=$?
  while kill -0 "$chpc_child" 2>/dev/null; do wait "$chpc_child"; chpc_code=$?; done
  wait "$chpc_child" 2>/dev/null; chpc_again=$?
  [ "$chpc_again" -eq 127 ] || chpc_code=$chpc_again
}}
command exec 9>> "$chpc_dir/lock" && flock 9 && [ -e "$chpc_dir/request.json" ] || exit 90
chpc_put boot_id "$(cat /proc/sys/kernel/random/boot_id 2>/dev/null)" && chpc_put pid $$ || {{
  rm -f "$chpc_dir/launched"; exit 1; }}
chpc_sync "$chpc_dir/pid" "$chpc_dir"
exec 8>&- 9>&-
cd "$chpc_dir/run" || {{ chpc_finish 90; exit 90; }}
exec >> "$chpc_dir/run/log" 2>&1
chpc_put state running

chpc_setup=1
trap 'chpc_setup_ended "$?"' EXIT
# the environment's setup lines, as given (trusted)
module load openmpi/4.1
set +eu; unset IFS; chpc_setup=

export OMP_NUM_THREADS=4 TMPDIR=/local/tmp PATH=/opt/solver/18.1.0/bin:"$PATH"
export OMPI_MCA_hwloc_base_binding_policy=none HYDRA_BIND=none
export PRTE_MCA_hwloc_default_binding_policy=none

# the memory cap, where systemd-run --user works: the run goes on without it elsewhere
if timeout 10 systemd-run --user --scope --quiet -p MemoryMax=8192M -p MemorySwapMax=0 \\
    -- true >/dev/null 2>&1; then
  set -- systemd-run --user --scope --quiet --unit=chpc-{RUN_ID}-1 \\
    -p MemoryMax=8192M -p MemorySwapMax=0 --
  chpc_put memory_cap systemd
else
  set --
  echo "The memory isn't capped: systemd-run --user doesn't work on this machine."
  chpc_put memory_cap uncapped
fi
if [ -n "$chpc_cancel" ] || [ -e "$chpc_dir/cancel_requested" ]; then
  chpc_cancel=1; chpc_finish 143; exit 143
fi
timeout --kill-after=30 3600 \\
  "$@" \\
  taskset -c "$(cat "$chpc_dir/cores")" \\
  python3 solver.py 'case one.json' </dev/null &
chpc_child=$!
chpc_limit_at=$(($(cut -d. -f1 /proc/uptime) + 3600))
[ -z "$chpc_cancel" ] || kill -TERM "$chpc_child" 2>/dev/null
chpc_wait
chpc_ended=1
chpc_finish "$chpc_code"
"""
    )


def test_run_sh_without_limits_runs_the_command_on_its_cores_alone() -> None:
    """No time limit or memory limit: no ``timeout`` or ``systemd-run``, only ``taskset``."""
    script = run_script(_request_file(FOLDER, SOLVER), DEV, TMPDIR)

    assert (
        'taskset -c "$(cat "$chpc_dir/cores")" \\\n'
        "  python3 solver.py 'case one.json' </dev/null &\n"
    ) in script
    for cap in ("timeout", "systemd-run"):
        assert cap not in script


def test_run_sh_quotes_the_paths() -> None:
    """A folder, a tmpdir or an environment path with a space or a quote stays one word."""
    folder = PurePosixPath("/scratch/it's mine/run")
    environment = Environment(name="dev", path=PurePosixPath("/opt/my solver"))

    script = run_script(_request_file(folder, SOLVER), environment, PurePosixPath("/my tmp"))

    assert "chpc_dir='/scratch/it'\"'\"'s mine/run'\n" in script
    assert "TMPDIR='/my tmp' PATH='/opt/my solver/bin':\"$PATH\"" in script


def test_a_relative_run_folder_is_refused() -> None:
    """``run.sh`` and the creation need an absolute folder: a relative one depends on the cwd."""
    request_file = _request_file(PurePosixPath("my-app/run"), SOLVER)

    with pytest.raises(ValueError, match="absolute"):
        run_script(request_file, DEV, TMPDIR)
    with pytest.raises(ValueError, match="absolute"):
        create_run_folder(LocalTransport(), request_file, "", timeout=30)


def test_a_run_id_unfit_for_a_unit_name_is_refused_with_a_memory_limit() -> None:
    """The memory cap's ``systemd-run`` unit is named after the run ID: it must be a valid name."""
    request_file = _request_file(FOLDER, SOLVER, Resources(memory_mb=1024))
    request_file = RequestFile(
        attempt=Attempt(
            run_id="my run", number=1, request=request_file.attempt.request, folder=FOLDER
        ),
        computer="laptop",
    )

    with pytest.raises(ValueError, match="my run"):
        run_script(request_file, DEV, TMPDIR)


def test_a_relative_memory_cgroup_is_refused_and_one_without_a_memory_limit_is_left_out() -> None:
    """The cgroup's path goes into ``run.sh`` as it is: a relative one would depend on the cwd."""
    capped = _request_file(FOLDER, SOLVER, Resources(memory_mb=1024))

    with pytest.raises(ValueError, match="absolute"):
        run_script(capped, DEV, TMPDIR, memory_cgroup=PurePosixPath("runs"))
    script = run_script(
        _request_file(FOLDER, SOLVER), DEV, TMPDIR, memory_cgroup=PurePosixPath("/r")
    )
    assert "chpc_cgroup" not in script


@posix_only  # the folder is made by sh
def test_request_json_is_written_in_the_oldest_format_that_holds_its_request(
    tmp_path: Path,
) -> None:
    """Without a label or named inputs, format 1, which an older version reads; else 2.

    Inputs from earlier runs, or a run kept on the machine: 3. Allowed cores: 4.

    An older version, which reads format 1 only, then says the run is a newer version's.
    """
    plain = _request_file(remote_path(tmp_path / "plain"), SOLVER)
    request = attrs.evolve(plain.attempt.request, label="beam")
    labelled = RequestFile(
        attempt=attrs.evolve(plain.attempt, request=request, folder=remote_path(tmp_path / "b")),
        computer="laptop",
    )
    request = attrs.evolve(plain.attempt.request, input_paths=InputPaths((PurePosixPath("m"),)))
    named = RequestFile(
        attempt=attrs.evolve(plain.attempt, request=request, folder=remote_path(tmp_path / "n")),
        computer="laptop",
    )

    earlier = EarlierInput(PurePosixPath("/w/run-1"), PurePosixPath("results/base"))
    continued = [
        RequestFile(
            attempt=attrs.evolve(
                plain.attempt, request=request, folder=remote_path(tmp_path / name)
            ),
            computer="laptop",
        )
        for name, request in (
            ("e", attrs.evolve(plain.attempt.request, earlier_inputs=(earlier,))),
            ("k", attrs.evolve(plain.attempt.request, keep_on_machine=True)),
        )
    ]
    resources = Resources(allowed_cores=(2, 3))
    pinned = RequestFile(
        attempt=attrs.evolve(
            plain.attempt,
            request=attrs.evolve(plain.attempt.request, resources=resources),
            folder=remote_path(tmp_path / "a"),
        ),
        computer="laptop",
    )

    texts: list[str] = []
    for request_file in (plain, labelled, named, *continued, pinned):
        create_run_folder(LocalTransport(), request_file, "", timeout=30)
        texts.append((Path(request_file.attempt.folder.as_posix()) / "request.json").read_text())

    assert texts[0].startswith('{\n  "format_version": 1,\n')
    assert '"label"' not in texts[0]
    assert from_versioned_json(texts[0], RequestFile) == plain
    assert texts[1].startswith('{\n  "format_version": 2,\n')
    assert from_versioned_json(texts[1], RequestFile, REQUEST_FORMAT) == labelled
    with pytest.raises(NewerFormatError, match="in format 2"):
        from_versioned_json(texts[1], RequestFile)
    assert texts[2].startswith('{\n  "format_version": 2,\n')
    assert from_versioned_json(texts[2], RequestFile, REQUEST_FORMAT) == named
    for text, request_file in zip(texts[3:5], continued):
        assert text.startswith('{\n  "format_version": 3,\n')
        assert from_versioned_json(text, RequestFile, REQUEST_FORMAT) == request_file
        with pytest.raises(NewerFormatError, match="in format 3"):
            from_versioned_json(text, RequestFile, 2)
    assert '"earlier_inputs"' not in texts[2]
    assert '"keep_on_machine"' not in texts[2]
    assert texts[5].startswith('{\n  "format_version": 4,\n')
    assert from_versioned_json(texts[5], RequestFile, REQUEST_FORMAT) == pinned
    with pytest.raises(NewerFormatError, match="in format 4"):
        from_versioned_json(texts[5], RequestFile, 3)
    assert all('"allowed_cores"' not in text for text in texts[:5])


def test_request_json_is_read_from_its_stored_form() -> None:
    """The form that run folders already on machines hold, written by hand."""
    text = json.dumps(
        {
            "format_version": 1,
            "attempt": {
                "run_id": RUN_ID,
                "number": 2,
                "request": {
                    "machine": "server",
                    "environment": "dev",
                    "command": {"program": "python3", "arguments": ["solver.py"]},
                    "input_folder": "/home/user/case",
                    "resources": {
                        "threads": 4,
                        "ranks": 0,
                        "memory_mb": None,
                        "time_limit_s": 3600,
                    },
                    "external_inputs": [],
                    "exclusions": ["*.tmp"],
                },
                "folder": str(FOLDER),
            },
            "computer": "laptop",
        }
    )

    request_file = from_versioned_json(text, RequestFile)

    assert request_file == RequestFile(
        attempt=Attempt(
            run_id=RUN_ID,
            number=2,
            request=RunRequest(
                machine="server",
                environment="dev",
                command=Command("python3", ("solver.py",)),
                input_folder=LocalPath("/home/user/case"),
                resources=Resources(threads=4, time_limit_s=3600),
                exclusions=("*.tmp",),
            ),
            folder=FOLDER,
        ),
        computer="laptop",
    )


# ---------------------------------------------------------------------------------------------
# The folder's creation, on each transport


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@posix_only
def test_the_run_folder_holds_its_files_for_the_account_only(
    transport: Transport, tmp_path: Path
) -> None:
    """``run/``, ``holder``, ``request.json`` and ``run.sh``, for the account only (ROADMAP §15).

    The computer that starts the run holds it. ``lock`` is there from the start: a removal needs
    no new file on a full disk.
    """
    folder = tmp_path / RUN_ID
    request_file = _request_file(remote_path(folder), SOLVER)

    create_run_folder(transport, request_file, "#!/bin/sh\n", timeout=30)

    names = ["cannot_start", "holder", "lock", "request.json", "run", "run.sh"]
    assert sorted(p.name for p in folder.iterdir()) == names
    assert from_versioned_json((folder / "request.json").read_text(), RequestFile) == request_file
    assert (folder / "holder").read_text() == f"{request_file.computer}\n"
    assert (folder / "run.sh").read_text() == "#!/bin/sh\n"
    assert _mode(folder / "holder") == 0o600
    assert _mode(folder) == 0o700
    assert _mode(folder / "run") == 0o700
    assert _mode(folder / "request.json") == 0o600
    assert _mode(folder / "run.sh") == 0o600


@posix_only
def test_a_run_folder_with_a_request_has_its_lock_and_its_holder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``request.json`` comes after them in the stream: a takeover reads it first.

    A ``lock`` that came later would replace the file that the takeover holds.
    """
    names: list[str] = []
    run = LocalTransport.run

    def reads_the_stream(
        transport: LocalTransport,
        command: Sequence[str],
        *,
        timeout: float,
        stdin: Optional[bytes] = None,
    ) -> Completed:
        assert stdin is not None
        with tarfile.open(fileobj=io.BytesIO(stdin)) as archive:
            names.extend(archive.getnames())
        return run(transport, command, timeout=timeout, stdin=stdin)

    monkeypatch.setattr(LocalTransport, "run", reads_the_stream)
    folder = tmp_path / RUN_ID

    create_run_folder(
        LocalTransport(), _request_file(remote_path(folder), SOLVER), "#!/bin/sh\n", timeout=30
    )

    assert {"lock", "holder"} <= set(names[: names.index("request.json")])


@posix_only
def test_a_run_folder_that_exists_is_never_written_into(
    transport: Transport, tmp_path: Path
) -> None:
    """Two runs with the same ID: the second gets ``RunFolderExistsError``, the first is kept."""
    folder = tmp_path / RUN_ID
    first = _request_file(remote_path(folder), SOLVER)
    create_run_folder(transport, first, "first\n", timeout=30)
    second = _request_file(remote_path(folder), Command("other"))

    with pytest.raises(RunFolderExistsError, match=RUN_ID):
        create_run_folder(transport, second, "second\n", timeout=30)

    assert (folder / "run.sh").read_text() == "first\n"
    assert from_versioned_json((folder / "request.json").read_text(), RequestFile) == first


@posix_only
def test_a_run_folder_in_a_missing_workspace_is_not_made(
    transport: Transport, tmp_path: Path
) -> None:
    """Only the run folder is made: ``start`` makes the workspace before, if it is missing."""
    folder = tmp_path / "missing" / RUN_ID

    with pytest.raises(RunFolderError, match="couldn't be made") as caught:
        create_run_folder(transport, _request_file(remote_path(folder), SOLVER), "", timeout=30)

    assert not isinstance(caught.value, RunFolderExistsError)
    assert not (tmp_path / "missing").exists()


@posix_only
def test_a_run_folder_half_made_is_removed(
    transport: Transport, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the files can't be unpacked, no folder is left without its ``request.json``."""
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "tar").write_text("#!/bin/sh\necho 'tar: disk full' >&2\nexit 2\n")
    (tools / "tar").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    folder = tmp_path / RUN_ID

    with pytest.raises(RunFolderError, match="disk full"):
        create_run_folder(transport, _request_file(remote_path(folder), SOLVER), "", timeout=30)

    assert not folder.exists()


# ---------------------------------------------------------------------------------------------
# run.sh as it runs: the files it writes, its exit code, a cancel

linux_only = pytest.mark.skipif(sys.platform != "linux", reason="run.sh needs timeout and /proc")

_DEADLINE_S = 30


def _wait_for(path: Path, folder: Path) -> None:
    deadline = time.monotonic() + _DEADLINE_S
    while not path.exists():
        if time.monotonic() > deadline:
            files = sorted(p.name for p in folder.rglob("*"))
            # not pytest.fail: ty 1.2 misreads the decorator pytest wraps it in
            msg = f"{path.name} never appeared; the folder holds {files}"
            raise AssertionError(msg)
        time.sleep(0.01)


class _StartedRun:
    def __init__(self, folder: Path, process: subprocess.Popen[bytes]) -> None:
        self.folder = folder
        self.process = process

    def read(self, name: str) -> str:
        return (self.folder / name).read_text()

    def wait_for_end(self) -> None:
        _wait_for(self.folder / "exit_code", self.folder)
        self.process.wait(timeout=_DEADLINE_S)


class _Runs:
    """Makes run folders in a test's folder and starts their ``run.sh``, each in a new session."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.started: list[_StartedRun] = []

    def make(
        self,
        command: Command,
        resources: Resources = NO_LIMITS,
        setup: tuple[str, ...] = (),
        memory_cgroup: Optional[Path] = None,
    ) -> Path:
        folder = self.root / RUN_ID
        request_file = _request_file(remote_path(folder), command, resources)
        environment = Environment(name="dev", path=PurePosixPath("/opt/solver"), setup=setup)
        cgroup = None if memory_cgroup is None else remote_path(memory_cgroup)
        script = run_script(request_file, environment, remote_path(self.root), memory_cgroup=cgroup)
        create_run_folder(LocalTransport(), request_file, script, timeout=30)
        # as a booking leaves it: one core of this computer
        (folder / "cores").write_text(f"{min(os.sched_getaffinity(0))}\n")
        return folder

    def start(self, folder: Path) -> _StartedRun:
        process = subprocess.Popen(  # noqa: S603 (the test's own run.sh)
            ["sh", str(folder / "run.sh")],  # noqa: S607 (sh from PATH, as on a machine)
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        run = _StartedRun(folder, process)
        self.started.append(run)
        return run

    def make_and_start(
        self,
        command: Command,
        resources: Resources = NO_LIMITS,
        setup: tuple[str, ...] = (),
        memory_cgroup: Optional[Path] = None,
    ) -> _StartedRun:
        return self.start(self.make(command, resources, setup, memory_cgroup))


@pytest.fixture
def runs(tmp_path: Path) -> Iterator[_Runs]:
    """Make and start runs; kill each one's session after the test, even when it fails."""
    runs = _Runs(tmp_path)
    yield runs
    for run in runs.started:
        # The session outlives run.sh: timeout and the command are in it too.
        subprocess.run(["pkill", "-KILL", "-s", str(run.process.pid)], check=False)  # noqa: S603, S607
        run.process.wait(timeout=_DEADLINE_S)


@linux_only
def test_run_sh_writes_the_command_s_exit_code_and_its_files(runs: _Runs, tmp_path: Path) -> None:
    """The command runs in ``run/`` with its threads and tmpdir; ``exit_code`` is its code."""
    command = Command(
        "sh", ("-c", 'echo "threads=$OMP_NUM_THREADS tmpdir=$TMPDIR cwd=$PWD"; exit 3')
    )
    run = runs.make_and_start(command, Resources(threads=2, time_limit_s=60))

    run.wait_for_end()

    assert run.read("exit_code") == "3\n"
    assert run.read("state") == "ended\n"
    assert run.read("pid") == f"{run.process.pid}\n"
    assert run.read("boot_id") == Path("/proc/sys/kernel/random/boot_id").read_text()
    assert run.read("run/log") == f"threads=2 tmpdir={tmp_path} cwd={run.folder / 'run'}\n"
    assert not (run.folder / "cancel_requested").exists()
    assert not (run.folder / "canceled").exists()
    assert not list(run.folder.glob("*.tmp"))


def _memory_cap_works() -> bool:
    """Return whether ``systemd-run --user`` makes scopes here, as Test connection checks."""
    if sys.platform != "linux" or shutil.which("systemd-run") is None:
        return False
    probe = ["systemd-run", "--user", "--scope", "--quiet", "--", "true"]
    return subprocess.run(probe, capture_output=True, check=False, timeout=30).returncode == 0  # noqa: S603 (a fixed argv)


@pytest.mark.skipif(not _memory_cap_works(), reason="systemd-run --user doesn't work here")
def test_a_run_past_its_memory_cap_is_killed(runs: _Runs) -> None:
    """``MemoryMax`` kills the run, swap or not: it never goes on in the swap until its limit."""
    command = Command("python3", ("-c", "import time; b = b'x' * (512 << 20); time.sleep(60)"))
    run = runs.make_and_start(command, Resources(memory_mb=64, time_limit_s=20))

    run.wait_for_end()

    assert run.read("exit_code") == "137\n"
    assert run.read("memory_cap") == "systemd\n"
    assert not (run.folder / "canceled").exists()


@linux_only
def test_a_run_is_capped_in_a_cgroup_of_its_own_under_the_machine_s_memory_cgroup(
    runs: _Runs, tmp_path: Path, on_path: Callable[[str, str], None]
) -> None:
    """``run.sh`` writes the cgroup's limits, then the command moves itself into it.

    A plain folder with a ``cgroup.procs`` stands in for the machine's cgroup: its files are
    written as the kernel's. A ``rmdir`` that keeps the folder lets the test read them.
    """
    on_path("systemd-run", "exit 1\n")  # the cgroup is tried first
    removals = tmp_path / "removals"
    on_path("rmdir", f'echo "$*" >> {removals}\n')
    cgroups = tmp_path / "cgroups"
    cgroups.mkdir()
    (cgroups / "cgroup.procs").touch()
    command = Command("sh", ("-c", "echo $$ > command_pid"))

    run = runs.make_and_start(command, Resources(memory_mb=64), memory_cgroup=cgroups)
    run.wait_for_end()

    assert run.read("exit_code") == "0\n"
    assert run.read("memory_cap") == "cgroup\n"
    cgroup = cgroups / f"chpc-{RUN_ID}-1"
    assert (cgroup / "memory.max").read_text() == "64M\n"
    assert (cgroup / "memory.swap.max").read_text() == "0\n"
    assert (cgroup / "memory.oom.group").read_text() == "1\n"
    assert (cgroup / "cgroup.procs").read_text() == run.read("run/command_pid")
    # recorded for the removal of the folder, and removed once the command has ended
    assert run.read("cgroup") == f"{cgroup}\n"
    assert removals.read_text() == f"{cgroup}\n"


@linux_only
@pytest.mark.parametrize(("kills", "out_of_memory"), [(1, True), (0, False)])
def test_a_kill_for_memory_in_the_run_s_cgroup_is_recorded(
    runs: _Runs,
    tmp_path: Path,
    on_path: Callable[[str, str], None],
    kills: int,
    out_of_memory: bool,  # noqa: FBT001 (pytest parameter)
) -> None:
    """``run.sh`` reads the kernel's count of kills in ``memory.events`` before the cgroup goes.

    The command plays the kernel: it writes the count, then ends by ``KILL``.
    """
    on_path("rmdir", "exit 0\n")
    cgroups = tmp_path / "cgroups"
    cgroups.mkdir()
    (cgroups / "cgroup.procs").touch()
    cgroup = cgroups / f"chpc-{RUN_ID}-1"
    kernel = f'printf "oom {kills}\\noom_kill {kills}\\n" > "$1/memory.events"; kill -KILL $$'
    command = Command("sh", ("-c", kernel, "sh", str(cgroup)))

    run = runs.make_and_start(command, Resources(memory_mb=64), memory_cgroup=cgroups)
    run.wait_for_end()

    assert run.read("exit_code") == "137\n"
    assert (run.folder / "out_of_memory").exists() is out_of_memory


@linux_only
def test_a_kill_for_memory_of_what_the_command_left_isn_t_the_command_s(
    runs: _Runs, tmp_path: Path, on_path: Callable[[str, str], None]
) -> None:
    """The kernel's kills are read as the command ends: it failed on its own, with its code."""
    on_path("rmdir", "exit 0\n")
    cgroups = tmp_path / "cgroups"
    cgroups.mkdir()
    (cgroups / "cgroup.procs").touch()
    events = cgroups / f"chpc-{RUN_ID}-1" / "memory.events"
    # it plays the kernel once run.sh ends it
    left = (
        f"(trap 'echo oom_kill 1 > {events}; exit' TERM; : > ../ready; "
        "while :; do sleep 0.05; done)"
    )
    command = Command(
        "sh", ("-c", f"{left} & while [ ! -e ../ready ]; do sleep 0.01; done; exit 3")
    )

    run = runs.make_and_start(command, Resources(memory_mb=64), memory_cgroup=cgroups)
    run.wait_for_end()

    assert events.read_text() == "oom_kill 1\n"
    assert run.read("exit_code") == "3\n"
    assert not (run.folder / "out_of_memory").exists()


def _cgroups_that_rmdir_removes_at_try(
    tmp_path: Path, on_path: Callable[[str, str], None], tries: int
) -> Path:
    """Return a stand-in for a machine's cgroup, whose run's cgroup goes at the given try.

    The kernel frees the processes of a run killed for memory, or canceled, a moment after the
    command has ended: until then, ``rmdir`` of its cgroup fails.
    """
    count = tmp_path / "tries"
    count.write_text("0")
    on_path(
        "rmdir",
        f'n=$(($(cat {count}) + 1)); echo "$n" > {count}\n'
        f'[ "$n" -ge {tries} ] || exit 1\n'
        'rm -r -- "$1"\n',
    )
    cgroups = tmp_path / "cgroups"
    cgroups.mkdir()
    (cgroups / "cgroup.procs").touch()
    return cgroups


@linux_only
def test_the_run_s_cgroup_is_removed_once_the_kernel_lets_it_go(
    runs: _Runs, tmp_path: Path, on_path: Callable[[str, str], None]
) -> None:
    """``rmdir`` is tried again after the command has ended, until the cgroup goes."""
    cgroups = _cgroups_that_rmdir_removes_at_try(tmp_path, on_path, 3)

    run = runs.make_and_start(Command("true"), Resources(memory_mb=64), memory_cgroup=cgroups)
    run.wait_for_end()

    assert run.read("exit_code") == "0\n"
    assert (tmp_path / "tries").read_text() == "3\n"
    assert not (cgroups / f"chpc-{RUN_ID}-1").exists()


@linux_only
def test_what_the_command_left_doesn_t_keep_the_run_s_cgroup(
    runs: _Runs, tmp_path: Path, on_path: Callable[[str, str], None]
) -> None:
    """``run.sh`` ends it before it removes the cgroup, which a process in it would keep."""
    on_path(
        "rmdir",
        'for pid in $(cat ../left); do [ ! -e "/proc/$pid" ] || exit 1; done\nrm -r -- "$1"\n',
    )
    cgroups = tmp_path / "cgroups"
    cgroups.mkdir()
    (cgroups / "cgroup.procs").touch()

    command = Command("sh", ("-c", _STAYS))
    run = runs.make_and_start(command, Resources(memory_mb=64), memory_cgroup=cgroups)
    run.wait_for_end()

    assert run.read("exit_code") == "0\n"
    assert not (cgroups / f"chpc-{RUN_ID}-1").exists()


@linux_only
def test_a_cgroup_that_stays_doesn_t_hold_the_end_of_the_run(
    runs: _Runs, tmp_path: Path, on_path: Callable[[str, str], None]
) -> None:
    """One that ``run.sh`` can't end keeps the cgroup: it gives up after its tries, and ends."""
    cgroups = _cgroups_that_rmdir_removes_at_try(tmp_path, on_path, 1000)

    run = runs.make_and_start(Command("true"), Resources(memory_mb=64), memory_cgroup=cgroups)
    run.wait_for_end()

    assert run.read("exit_code") == "0\n"
    assert run.read("state") == "ended\n"
    assert (tmp_path / "tries").read_text() == "31\n"  # the first try, and 30 more
    assert (cgroups / f"chpc-{RUN_ID}-1").exists()


@linux_only
@pytest.mark.parametrize("folder", ["missing", "not-a-cgroup"])
def test_a_memory_cgroup_that_doesn_t_work_leaves_the_cap_to_systemd_run(
    runs: _Runs, tmp_path: Path, on_path: Callable[[str, str], None], folder: str
) -> None:
    """A cgroup that can't be made doesn't stop the run: the log says why the cap is another.

    A folder without ``cgroup.procs``, such as a workspace given by mistake, isn't a cgroup:
    ``run.sh`` makes nothing there, and never says that a cap applies.
    """
    on_path("systemd-run", "exit 1\n")
    (tmp_path / "not-a-cgroup").mkdir()

    run = runs.make_and_start(
        Command("true"), Resources(memory_mb=64), memory_cgroup=tmp_path / folder
    )
    run.wait_for_end()

    assert list((tmp_path / "not-a-cgroup").iterdir()) == []
    assert run.read("exit_code") == "0\n"
    assert run.read("memory_cap") == "uncapped\n"
    assert run.read("run/log").splitlines() == [
        "The machine's memory cgroup doesn't work: systemd-run --user is tried.",
        "The memory isn't capped: systemd-run --user doesn't work on this machine.",
    ]


@linux_only
def test_a_run_goes_on_uncapped_where_systemd_run_doesn_t_work(
    runs: _Runs, on_path: Callable[[str, str], None]
) -> None:
    """Without a user session of systemd, the command runs: the folder and the log say how."""
    on_path("systemd-run", 'echo "Failed to connect to bus: No medium found" >&2; exit 1\n')

    run = runs.make_and_start(Command("sh", ("-c", "echo solved")), Resources(memory_mb=64))
    run.wait_for_end()

    assert run.read("exit_code") == "0\n"
    assert run.read("memory_cap") == "uncapped\n"
    log = (run.folder / "run" / "log").read_text()
    assert "solved" in log
    assert "The memory isn't capped: systemd-run --user doesn't work on this machine." in log
    assert "Failed to connect to bus" not in log


@linux_only
def test_a_systemd_run_that_doesn_t_answer_doesn_t_hold_the_run(
    runs: _Runs, on_path: Callable[[str, str], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A user bus that never answers: the try ends at its bound, and the run goes on uncapped.

    The bound is cut to 1 s, so that the test doesn't wait for the 10 s of a machine.
    """
    monkeypatch.setattr(runfolder, "_MEMORY_PROBE_S", 1)
    on_path("systemd-run", "exec sleep 600\n")

    run = runs.make_and_start(Command("sh", ("-c", "echo solved")), Resources(memory_mb=64))
    run.wait_for_end()

    assert run.read("exit_code") == "0\n"
    assert run.read("memory_cap") == "uncapped\n"
    assert "solved" in run.read("run/log")


@linux_only
def test_a_cancel_during_the_try_of_systemd_run_never_starts_the_command(
    runs: _Runs, on_path: Callable[[str, str], None], tmp_path: Path
) -> None:
    """``sh`` runs the trap once the try ends: the check that follows it ends the run there."""
    trying, go = tmp_path / "trying", tmp_path / "go"
    # it runs what follows --: the run's command too, if the cancel didn't stop it
    on_path(
        "systemd-run",
        f"touch {trying}\nwhile [ ! -e {go} ]; do sleep 0.01; done\n"
        'while [ "$1" != -- ]; do shift; done\nshift\nexec "$@"\n',
    )
    # TERM turned off: only the check before the start can keep the command from running
    no_kill = 'kill() { [ "$1" = -TERM ] || command kill "$@"; }'
    run = runs.make_and_start(Command("touch", ("ran",)), Resources(memory_mb=64), (no_kill,))
    _wait_for(trying, run.folder)

    os.kill(run.process.pid, signal.SIGTERM)
    go.touch()
    run.wait_for_end()

    assert run.read("exit_code") == "143\n"
    assert (run.folder / "canceled").exists()
    assert not (run.folder / "run" / "ran").exists()


@linux_only
def test_a_cancel_reaches_the_command_under_timeout(runs: _Runs) -> None:
    """``TERM`` to ``run.sh`` ends the command, though ``timeout`` has its own process group."""
    command = Command("sh", ("-c", "touch started; exec sleep 600"))
    run = runs.make_and_start(command, Resources(time_limit_s=600))
    _wait_for(run.folder / "run" / "started", run.folder)

    os.kill(run.process.pid, signal.SIGTERM)
    run.wait_for_end()

    # GNU timeout gives the command's code; uutils' gives 124, as for its time limit
    assert run.read("exit_code") in {"143\n", "124\n"}
    assert run.read("state") == "ended\n"
    assert (run.folder / "cancel_requested").exists()
    assert (run.folder / "canceled").exists()


@linux_only
def test_a_cancel_after_the_time_limit_leaves_the_run_to_timeout(runs: _Runs) -> None:
    """Past the limit, ``timeout`` has sent ``TERM``: ``run.sh`` forwards no second one."""
    # the command notes each TERM, and ends only when the test lets it
    script = 'trap "echo TERM >> ../terms" TERM; while [ ! -e ../go ]; do sleep 0.01; done'
    run = runs.make_and_start(Command("sh", ("-c", script)), Resources(time_limit_s=1))
    _wait_for(run.folder / "terms", run.folder)

    os.kill(run.process.pid, signal.SIGTERM)
    _wait_for(run.folder / "cancel_requested", run.folder)
    (run.folder / "go").touch()
    run.wait_for_end()

    assert run.read("terms") == "TERM\n"
    assert run.read("exit_code") == "124\n"
    assert not (run.folder / "canceled").exists()


@linux_only
def test_a_command_that_ends_while_run_sh_handles_a_cancel_keeps_its_code(runs: _Runs) -> None:
    """The cancel interrupts ``wait``, then the command ends: its code is kept, not ``143``."""
    waiting = 'wait() { : > ../waiting; command wait "$@"; }'
    # the handler's touch lets the command end, and returns once the shell has reaped it
    ending = (
        'touch() { command touch "$@"; : > ../go; '
        'while kill -0 "$chpc_child" 2>/dev/null; do sleep 0.01; done; }'
    )
    command = Command("sh", ("-c", "while [ ! -e ../go ]; do sleep 0.01; done; exit 3"))
    run = runs.make_and_start(command, setup=(waiting, ending))
    _wait_for(run.folder / "waiting", run.folder)

    os.kill(run.process.pid, signal.SIGTERM)
    run.wait_for_end()

    assert run.read("exit_code") == "3\n"
    assert (run.folder / "cancel_requested").exists()
    assert not (run.folder / "canceled").exists()


# a process that ignores TERM, and goes on until the test's folder goes: its pid is in ``left``
_STAYS = (
    "for n in 1 2; do "
    "(trap '' TERM; : > ../trapped$n; while [ -e ../request.json ]; do sleep 0.05; done) & "
    "echo $! >> ../left.tmp; done; "
    "while [ ! -e ../trapped1 ] || [ ! -e ../trapped2 ]; do sleep 0.01; done; "
    "mv ../left.tmp ../left"
)


def _left_goes_on(run: _StartedRun) -> bool:
    """Return whether a process that the run left computes."""
    return any(_goes_on(int(pid)) for pid in run.read("left").split())


def _goes_on(pid: int) -> bool:
    """Return whether the process computes: a zombie has ended, whoever reaps it."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return False
    return stat.rpartition(")")[2].split()[0] not in {"Z", "X"}


@linux_only
@pytest.mark.parametrize(
    ("end", "code"), [("itself", {"3\n"}), ("time limit", {"124\n"}), ("cancel", {"143\n"})]
)
def test_no_process_of_the_command_goes_on_once_exit_code_is_written(
    runs: _Runs, end: str, code: set[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """``exit_code`` frees the run's cores: what the command left has ended, even without TERM."""
    monkeypatch.setattr(runfolder, "KILL_AFTER_S", 5)  # 30 s would only make the test longer
    last = "exit 3" if end == "itself" else "exec sleep 600"
    limits = Resources(time_limit_s=5) if end == "time limit" else NO_LIMITS
    run = runs.make_and_start(Command("sh", ("-c", f"{_STAYS}; {last}")), limits)
    _wait_for(run.folder / "left", run.folder)
    if end == "cancel":
        os.kill(run.process.pid, signal.SIGTERM)

    _wait_for(run.folder / "exit_code", run.folder)

    assert not _left_goes_on(run)
    run.wait_for_end()
    assert run.read("exit_code") in code
    assert (run.folder / "canceled").exists() is (end == "cancel")
    assert "in the background: ended with" in run.read("run/log")


@linux_only
def test_a_setup_line_that_ends_run_sh_under_nounset_fails_the_run(
    runs: _Runs, tmp_path: Path
) -> None:
    """The end of a run with a memory cgroup reads a variable that is set after the setup."""
    cgroups = tmp_path / "cgroups"
    cgroups.mkdir()
    (cgroups / "cgroup.procs").touch()

    run = runs.make_and_start(
        Command("true"), Resources(memory_mb=64), memory_cgroup=cgroups, setup=("set -eu; false",)
    )
    run.wait_for_end()

    assert run.read("exit_code") == f"{EXIT_SETUP}\n"


@linux_only
def test_a_canceled_run_that_a_setup_line_ends_is_canceled(runs: _Runs) -> None:
    """A cancel that found no ``pid`` leaves only its mark, which the end of the run reads."""
    setup = (": > ../cancel_requested; exit 7",)
    run = runs.make_and_start(Command("true"), setup=setup)

    run.wait_for_end()

    assert (run.folder / "canceled").exists()


@linux_only
def test_a_process_whose_main_thread_has_ended_doesn_t_go_on_after_the_run(runs: _Runs) -> None:
    """Its other threads compute, though Linux shows it as a zombie."""
    program = shlex.join([sys.executable, "-c", MAIN_THREAD_ENDED, "../ready"])
    leaves = f"{program} & echo $! > ../left; while [ ! -e ../ready ]; do sleep 0.01; done; exit 3"
    run = runs.make_and_start(Command("sh", ("-c", leaves)))

    run.wait_for_end()

    assert run.read("exit_code") == "3\n"
    assert "in the background: ended with" in run.read("run/log")
    stat = Path("/proc") / run.read("left").strip() / "stat"
    # gone, or a true zombie, of one thread, until the machine's init reaps it
    assert (
        not stat.exists() or stat.read_text(errors="replace").rpartition(")")[2].split()[17] == "1"
    )


@linux_only
@pytest.mark.parametrize("end", ["time limit", "cancel", "cancel before the limit"])
def test_a_solver_under_a_shell_has_time_to_save_its_results(runs: _Runs, end: str) -> None:
    """The shell ends at once on ``TERM``: ``run.sh`` waits for the solver as ``timeout`` would.

    One ``TERM`` alone reaches the solver: a second one would break its save.
    """
    solver = (
        "trap 'echo TERM >> ../terms; sleep 6; echo saved > ../saved; exit' TERM; : > ../ready; "
        "while [ -e ../request.json ]; do sleep 0.05; done"
    )
    command = Command("sh", ("-c", f"sh -c {shlex.quote(solver)}; : > ../never"))
    limits = {"time limit": Resources(time_limit_s=5), "cancel": NO_LIMITS}
    run = runs.make_and_start(command, limits.get(end, Resources(time_limit_s=600)))
    _wait_for(run.folder / "ready", run.folder)
    if end != "time limit":
        os.kill(run.process.pid, signal.SIGTERM)

    run.wait_for_end()

    assert run.read("saved") == "saved\n"
    assert run.read("terms") == "TERM\n"
    # uutils' timeout gives 124 for a cancel too: canceled tells the two ends apart
    assert run.read("exit_code") in ({"124\n"} if end == "time limit" else {"124\n", "143\n"})
    assert (run.folder / "canceled").exists() is (end != "time limit")
    assert not (run.folder / "never").exists()


@linux_only
@pytest.mark.parametrize(
    "setup",
    ["IFS=:", "IFS=$(printf '\\n\\t.'); IFS=${IFS%.}", "set -e", "set -u"],
    ids=["ifs-colon", "ifs-newline-tab", "errexit", "nounset"],
)
def test_the_shell_options_of_the_setup_keep_no_process_after_the_run(
    runs: _Runs, setup: str
) -> None:
    """The setup lines run in ``run.sh``'s shell: what they set doesn't change its own lines."""
    run = runs.make_and_start(Command("sh", ("-c", f"{_STAYS}; exit 3")), setup=(setup,))

    run.wait_for_end()

    assert run.read("exit_code") == "3\n"
    assert not _left_goes_on(run)


@linux_only
@pytest.mark.parametrize(
    ("setup", "code"), [("set -e; (exit 7)", 7), ("exit 124", 124), ("exit 0", 0)]
)
def test_a_setup_line_that_ends_run_sh_fails_the_run(runs: _Runs, setup: str, code: int) -> None:
    """The command never started: the run ends with a code of its own, the line's in the log."""
    run = runs.make_and_start(Command("sh", ("-c", ": > ../started")), setup=(setup,))

    run.wait_for_end()

    assert run.read("exit_code") == f"{EXIT_SETUP}\n"
    assert f"The environment's setup lines ended the run (exit code {code})" in run.read("run/log")
    assert not (run.folder / "started").exists()


@linux_only
def test_a_process_that_the_setup_started_ends_with_the_run(runs: _Runs) -> None:
    """It gets ``TERM`` first, and can clean up."""
    stays = (
        "(trap 'echo cleaned > ../cleaned; exit' TERM; : > ../ready; "
        "while :; do sleep 0.05; done) & echo $! > ../left"
    )
    ready = "while [ ! -e ../ready ]; do sleep 0.01; done"
    run = runs.make_and_start(Command("true"), setup=(stays, ready))

    run.wait_for_end()

    assert run.read("exit_code") == "0\n"
    assert not _left_goes_on(run)
    assert run.read("cleaned") == "cleaned\n"


@linux_only
def test_a_process_that_no_signal_ends_doesn_t_hold_the_run_for_ever(runs: _Runs) -> None:
    """``run.sh`` gives up after its tries, such as on a file system that doesn't answer."""
    no_signal = 'kill() { [ "$1" != -0 ] || command kill "$@"; }'
    run = runs.make_and_start(Command("sh", ("-c", f"{_STAYS}; exit 3")), setup=(no_signal,))

    run.wait_for_end()

    assert run.read("exit_code") == "3\n"
    assert _left_goes_on(run)


@linux_only
def test_a_process_about_to_end_after_the_command_gets_no_signal(runs: _Runs) -> None:
    """One that writes its last lines, such as ``tee`` in bash's ``> >(tee log)``, ends alone."""
    # the first wait of run.sh lasts until the process has written its end
    waits = (
        "sleep() { : > ../waiting; "
        "while [ ! -e ../written ]; do command sleep 0.01; done; command sleep 0.1; }"
    )
    ending = (
        "(trap 'echo TERM > ../signal' TERM; "
        "while [ ! -e ../waiting ]; do sleep 0.01; done; echo whole > ../written) &"
    )
    run = runs.make_and_start(Command("sh", ("-c", ending)), setup=(waits,))

    run.wait_for_end()

    assert run.read("written") == "whole\n"
    assert not (run.folder / "signal").exists()
    assert "in the background: ended with" not in run.read("run/log")


@linux_only
def test_a_cancel_during_the_setup_never_starts_the_command(runs: _Runs) -> None:
    """A cancel before the command starts ends the run there, with ``exit_code`` written."""
    gate = "touch ../in_setup; while [ ! -e ../go ]; do sleep 0.01; done"
    # TERM turned off: a command once started runs to its end, so only the check before the
    # start can keep it from running
    no_kill = 'kill() { [ "$1" = -TERM ] || command kill "$@"; }'
    run = runs.make_and_start(Command("touch", ("ran",)), setup=(gate, no_kill))
    _wait_for(run.folder / "in_setup", run.folder)

    os.kill(run.process.pid, signal.SIGTERM)
    (run.folder / "go").touch()
    run.wait_for_end()

    assert run.read("exit_code") == "143\n"
    assert run.read("state") == "ended\n"
    assert (run.folder / "cancel_requested").exists()
    assert (run.folder / "canceled").exists()
    assert not (run.folder / "run" / "ran").exists()


@linux_only
def test_run_sh_waits_for_a_removal_then_starts_nothing(runs: _Runs, tmp_path: Path) -> None:
    """A removal holds the lock as ``run.sh`` starts: ``run.sh`` waits, then finds no folder."""
    ran, held, gate = tmp_path / "ran", tmp_path / "held", tmp_path / "go"
    folder = runs.make(Command("touch", (str(ran),)))
    # the removal: it holds the folder's lock, and removes the folder once the gate opens
    removal = subprocess.Popen(  # noqa: S603 (an argv list)
        [  # noqa: S607 (flock, from PATH as on a machine)
            "flock",
            str(folder / "lock"),
            "sh",
            "-c",
            'touch "$1"; while [ ! -e "$2" ]; do sleep 0.01; done; rm -rf -- "$3"',
            "sh",
            str(held),
            str(gate),
            str(folder),
        ]
    )
    try:
        _wait_for(held, tmp_path)
        run = runs.start(folder)
        _wait_for_flock_in(run.process.pid)
        assert not (folder / "pid").exists()
    finally:
        gate.touch()
        removal.wait(timeout=_DEADLINE_S)

    assert run.process.wait(timeout=_DEADLINE_S) == EXIT_NO_RUN_FOLDER
    assert not ran.exists()
    assert not folder.exists()


@linux_only
@pytest.mark.parametrize("name", ["boot_id", "pid"])
def test_run_sh_that_can_t_write_its_pid_never_starts_the_command(
    runs: _Runs, tmp_path: Path, name: str
) -> None:
    """A command without a ``pid`` would compute unseen, on cores that another run can take.

    Without ``launched``, the run can be launched again.
    """
    ran = tmp_path / "ran"
    folder = runs.make(Command("touch", (str(ran),)))
    (folder / "launched").touch()
    (folder / f"{name}.tmp").symlink_to("/dev/full")  # as a full disk: each write fails

    run = runs.start(folder)
    code = run.process.wait(timeout=_DEADLINE_S)

    assert not ran.exists()
    assert code == 1
    assert not (folder / "pid").exists()
    assert not (folder / "launched").exists()


def _wait_for_flock_in(session: int) -> None:
    """Wait until a ``flock`` of the session waits for its lock."""
    deadline = time.monotonic() + _DEADLINE_S
    probe = ["pgrep", "-s", str(session), "-x", "flock"]
    while subprocess.run(probe, capture_output=True, check=False).returncode:  # noqa: S603 (an argv list)
        if time.monotonic() > deadline:
            msg = f"no flock of session {session} waits for its lock"
            raise AssertionError(msg)
        time.sleep(0.01)


@linux_only
def test_run_sh_without_its_working_folder_still_ends(runs: _Runs) -> None:
    """``run/`` gone before the start: ``exit_code`` is written, so it isn't ``machine_stopped``."""
    folder = runs.make(Command("true"))
    (folder / "run").rmdir()

    run = runs.start(folder)
    run.wait_for_end()

    assert run.read("exit_code") == "90\n"
    assert run.read("state") == "ended\n"
