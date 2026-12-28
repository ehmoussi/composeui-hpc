"""A fake SLURM on your computer: ``sbatch``, ``squeue``, ``sacct``, ``scancel`` and others.

``composeui_hpc.testing.fake_slurm`` puts its commands on ``PATH``, and names the folder of its
jobs in ``$FAKE_SLURM``. A job really runs: ``sbatch`` starts a process of its own that waits
until the queue lets the job go, runs its script, and ends what the script leaves, as ``slurmd``
does. It finds the job's processes by the ``SLURM_JOB_ID`` of their environment.

It knows the options that ComposeUI HPC uses, and prints what SLURM 22.05 prints.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

if TYPE_CHECKING:
    from collections.abc import Iterator

PARTITION = "main"
VERSION = "22.05.8"
_KILL_WAIT_S = 10.0  # KillWait, from TERM to KILL: enough to save on a slow computer
_ENDS_AT_ONCE = {"NODE_FAIL", "BOOT_FAIL", "OUT_OF_MEMORY"}
_SETTINGS = {
    "held": None,  # the reason why no job starts
    "refuses": None,  # what sbatch says of each job
    "loses": False,  # sbatch takes the job, and its answer is lost
    "down": False,  # no answer from slurmctld
    "forgets": False,  # squeue shows no job that has ended
    "accounts": "ok",  # see FakeSlurm.account
}


class Cluster:
    """The jobs and the settings of the fake SLURM, in a folder that its commands share."""

    def __init__(self, folder: Path) -> None:
        """Use ``folder``, made if missing."""
        self.folder = folder
        folder.mkdir(parents=True, exist_ok=True)

    @contextlib.contextmanager
    def changing(self) -> Iterator[dict[str, Any]]:
        """Give the cluster's data to read or change, one process at a time."""
        with (self.folder / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            path = self.folder / "cluster.json"
            data = (
                json.loads(path.read_text("utf-8"))
                if path.exists()
                else {"settings": dict(_SETTINGS), "jobs": {}}
            )
            yield data
            beside = path.with_suffix(".tmp")
            beside.write_text(json.dumps(data), "utf-8")
            beside.replace(path)

    def settings(self) -> dict[str, Any]:
        """Return the settings now."""
        with self.changing() as data:
            return dict(data["settings"])

    def jobs(self) -> dict[str, dict[str, Any]]:
        """Return each job by its ID, now."""
        with self.changing() as data:
            return dict(data["jobs"])

    def processes(self, job: str) -> list[int]:
        """Return the processes of a job: those that got its ``SLURM_JOB_ID``."""
        wanted = {f"SLURM_JOB_ID={job}".encode(), f"FAKE_SLURM={self.folder}".encode()}
        found = []
        for process in Path("/proc").glob("[0-9]*"):
            with contextlib.suppress(OSError):  # it has ended, or isn't the user's
                if wanted <= set((process / "environ").read_bytes().split(b"\0")):
                    found.append(int(process.name))
        return found

    def signal(self, job: str, number: int) -> None:
        """Send a signal to every process of a job."""
        for pid in self.processes(job):
            with contextlib.suppress(OSError):
                os.kill(pid, number)

    def end(self, job: str, verdict: str) -> None:
        """End a job as SLURM does, for the reason that ``verdict`` names.

        ``TERM`` to every process, then ``KILL``. A failed node, or the kernel for the memory,
        sends no ``TERM``.
        """
        with self.changing() as data:
            found = data["jobs"][job]
            if found["state"] == "PENDING":
                found["state"] = verdict
            if found["state"] != "RUNNING":
                return
            found["state"], found["verdict"] = "COMPLETING", verdict
        if verdict not in _ENDS_AT_ONCE:
            self.signal(job, signal.SIGCONT)
            self.signal(job, signal.SIGTERM)
            until = time.monotonic() + _KILL_WAIT_S
            while self.processes(job) and time.monotonic() < until:
                time.sleep(0.05)
        self.signal(job, signal.SIGKILL)


def _say(text: object) -> None:
    sys.stdout.write(f"{text}\n")


def _fail(text: str) -> NoReturn:
    sys.stderr.write(f"{text}\n")
    sys.exit(1)


def _given(args: list[str], *names: str, default: str = "") -> str:
    """Return the value of an option, as ``-n value`` or ``--name=value``; the last one wins."""
    value = default
    for index, arg in enumerate(args):
        for name in names:
            if arg == name and index + 1 < len(args):
                value = args[index + 1]
            elif arg.startswith(f"{name}="):
                value = arg.partition("=")[2]
    return value


def _sbatch(cluster: Cluster, args: list[str]) -> None:
    if "--version" in args:
        _say(f"slurm-wlm {VERSION}")
        return
    settings = cluster.settings()
    script = "" if "--wrap" in args else Path(args[-1]).read_text("utf-8")
    mark = "#SBATCH "
    lines = [line[len(mark) :] for line in script.splitlines() if line.startswith(mark)]
    options = [*lines, *args]
    partition = _given(options, "--partition", default=PARTITION)
    if partition != PARTITION:
        _fail(f"sbatch: error: invalid partition specified: {partition}")
    if settings["down"]:
        _fail("sbatch: error: Batch job submission failed: Unable to contact slurm controller")
    if settings["refuses"] is not None:
        _fail(f"sbatch: error: Batch job submission failed: {settings['refuses']}")
    if "--test-only" in args:
        sys.stderr.write("sbatch: Job 1 to start now\n")
        return
    with cluster.changing() as data:
        number = str(len(data["jobs"]) + 1)
        copy = cluster.folder / f"{number}.sh"  # SLURM runs the text that it was given
        copy.write_text(script, "utf-8")
        copy.chmod(0o700)
        data["jobs"][number] = {
            "name": _given(options, "--job-name"),
            "state": "PENDING",
            "verdict": None,
            "options": lines,
            "folder": str(Path.cwd()),
            "output": _given(options, "--output"),
            "script": None,
        }
    subprocess.Popen(  # noqa: S603 (this script)
        [sys.executable, "-I", __file__, "run-job", str(cluster.folder), number],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    if settings["loses"]:
        _fail("sbatch: error: Batch job submission failed: Socket timed out on send/recv operation")
    _say(number)


def _run_job(cluster: Cluster, number: str) -> None:
    """Run a job once the queue lets it go, then end what its script left."""
    script: subprocess.Popen[bytes] | None = None
    while script is None:
        with cluster.changing() as data:
            job = data["jobs"][number]
            if job["state"] != "PENDING":
                return
            if data["settings"]["held"] is None:
                with Path(job["folder"], job["output"]).open("ab") as output:
                    script = subprocess.Popen(  # noqa: S603 (the script of the test's run)
                        [str(cluster.folder / f"{number}.sh")],
                        cwd=job["folder"],
                        env={**os.environ, "SLURM_JOB_ID": number},
                        stdin=subprocess.DEVNULL,
                        stdout=output,
                        stderr=output,
                        start_new_session=True,
                    )
                job["state"], job["script"] = "RUNNING", script.pid
        time.sleep(0.05)
    code = script.wait()
    while cluster.processes(number):
        cluster.signal(number, signal.SIGKILL)
        time.sleep(0.02)
    with cluster.changing() as data:
        job = data["jobs"][number]
        job["state"] = job["verdict"] or ("FAILED" if code else "COMPLETED")


def _named(cluster: Cluster, names: str) -> Iterator[tuple[str, dict[str, Any]]]:
    for number, job in cluster.jobs().items():
        if job["name"] in names.split(","):
            yield number, job


def _goes_on(job: dict[str, Any]) -> bool:
    return job["state"] in {"PENDING", "RUNNING", "COMPLETING"}


def _squeue(cluster: Cluster, args: list[str]) -> None:
    settings = cluster.settings()
    if settings["down"]:
        _fail("slurm_load_jobs error: Unable to contact slurm controller (connect failure)")
    for number, job in _named(cluster, _given(args, "-n")):
        if _goes_on(job) or ("all" in args and not settings["forgets"]):
            reason = (settings["held"] or "None") if job["state"] == "PENDING" else "None"
            _say(f"{number}|{job['state']}|{job['name']}|{reason}")


def _sacct(cluster: Cluster, args: list[str]) -> None:
    accounts = cluster.settings()["accounts"]
    if accounts == "disabled":
        _fail("Slurm accounting storage is disabled")
    if accounts == "down":
        _fail("sacct: error: Problem talking to the database: Connection refused")
    if accounts == "late":
        return
    for number, job in _named(cluster, _given(args, "--name")):
        state = "CANCELLED by 1000" if job["state"] == "CANCELLED" else job["state"]
        _say(f"{number}|{job['name']}|{state}")


def _scancel(cluster: Cluster, args: list[str]) -> None:
    if cluster.settings()["down"]:
        _fail("scancel: error: Unable to contact slurm controller")
    number, name = args[-1], _given(args, "--signal")
    job = cluster.jobs().get(number)
    if job is None or not _goes_on(job):
        _fail(f"scancel: error: Kill job error on job id {number}: Job/step already completing")
    if not name or (name == "KILL" and job["state"] == "PENDING"):
        cluster.end(number, "CANCELLED")
    elif job["state"] == "PENDING":
        _fail(f"scancel: error: Kill job error on job id {number}: Job is pending execution")
    elif "--batch" in args:
        with contextlib.suppress(OSError):
            os.kill(job["script"], signal.Signals[f"SIG{name}"])
    else:
        if name == "KILL":  # SLURM says that such a job was canceled
            with cluster.changing() as data:
                data["jobs"][number]["verdict"] = data["jobs"][number]["verdict"] or "CANCELLED"
        cluster.signal(number, signal.Signals[f"SIG{name}"])


def _sinfo(cluster: Cluster, args: list[str]) -> None:
    if cluster.settings()["down"]:
        _fail("slurm_load_partitions: Unable to contact slurm controller (connect failure)")
    if _given(args, "-p", default=PARTITION) == PARTITION:
        _say(PARTITION if _given(args, "-o") == "%R" else os.cpu_count())


def _scontrol(cluster: Cluster, args: list[str]) -> None:
    if cluster.settings()["down"]:
        _fail("slurm_load_ctl_conf error: Unable to contact slurm controller (connect failure)")
    if args == ["show", "config"]:
        _say(f"{'SLURM_VERSION':<24}= {VERSION}")


def main(command: str, args: list[str]) -> None:
    """Run one command of the fake SLURM, or one of its jobs."""
    if command == "run-job":
        _run_job(Cluster(Path(args[0])), args[1])
        return
    run = {
        "sbatch": _sbatch,
        "squeue": _squeue,
        "sacct": _sacct,
        "scancel": _scancel,
        "sinfo": _sinfo,
        "scontrol": _scontrol,
    }[command]
    run(Cluster(Path(os.environ["FAKE_SLURM"])), args)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2:])
