"""Submit, read and cancel the runs of a SLURM cluster, on its login node.

ComposeUI HPC runs this script as ``python3 -c <this script> <mode> ...``, on the login node's
Python, which can be as old as 3.6 (RHEL 8). It uses the standard library only, no syntax newer than
3.6, and ASCII only.

    launch <run folder> <seconds that sbatch has> <size of cannot_start>
    states <run folder>...
    cancel <run folder> <grace in seconds> <seconds after it>
    over <run folder>
    shown <run folder>
    refresh <run folder>
    cores <partition, or nothing>
    check <partition, or nothing> <option of sbatch>...

- ``launch`` submits the run, under the run folder's lock.
- ``states`` prints a line of JSON per folder: what its files and SLURM say. The provider decides
  the state from it.
- ``cancel`` returns once the run has ended.
- ``over`` ends with 0 when the run can't go on, and with ``EXIT_GOES_ON`` when it can.
- ``shown`` does the same for a run without a job in ``squeue``.
- ``refresh`` makes this machine see every file that the run wrote, before they are listed.
- ``cores`` prints the most cores of a node.
- ``check`` prints what Test connection asks of SLURM, as a line of JSON. It submits nothing.

A run's job is found by its name, which the file ``slurm`` of its folder holds. The file ``claim``
says who decides whether the command starts: ``run.sh`` with its job, a cancel, or the check that
finds every job of the run ended before any claim. Only one can make it (ROADMAP section 9).
"""

# Python 3.6 has no "from __future__ import annotations": the annotations come from typing.
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    import ctypes
except ImportError:  # a small python3 can lack it
    ctypes = None  # type: ignore[assignment]

EXIT_STARTED = 4  # the run was submitted already
EXIT_GOES_ON = 79
EXIT_NOT_STARTED = 80  # SLURM refused the run, or gave no answer: the reason is on standard error

LATE_S = 90.0
"""How long a run without its ``exit_code`` can still get one, once its job has left ``squeue``.

``squeue`` can lose a job for a moment, and a file system can be late: an attribute cache of NFS
lasts 60 s by default. ``refresh`` goes past that cache, which can last longer.
"""

COMMAND_S = 25.0  # what a command of SLURM has to answer
KILLED = 137
TERMINATED = 143  # a TERM ended the command: SLURM's, if watch.py hadn't its own yet

OTHER_KIND = "The run wasn't started by SLURM: change the machine's kind back to act on it."

#: the states of a job that has ended: any other, also one that this version doesn't know, goes on
ENDED = {
    "BOOT_FAIL",
    "CANCELLED",
    "COMPLETED",
    "DEADLINE",
    "FAILED",
    "NODE_FAIL",
    "OUT_OF_MEMORY",
    "PREEMPTED",
    "REVOKED",
    "TIMEOUT",
}
DISABLED = "accounting storage is disabled"  # sacct's words on a cluster without accounting
OLDEST = (17, 11, 1)  # an older SLURM says COMPLETED of a job whose script a signal killed
VERSION_S = 5.0  # what the version has to be read: a launch goes on without it
#: sbatch's words when the job can have been taken all the same
NO_ANSWER = ("timed out", "Zero Bytes")
#: the user's own defaults that say where a run goes: the script's options win over them
DEFAULTS = ("ACCOUNT", "CONSTRAINT", "PARTITION", "QOS", "RESERVATION", "WCKEY")


class SlurmError(Exception):
    """A command of SLURM failed or gave no answer: nothing is known of the runs."""


class Job:
    """What ``squeue`` or ``sacct`` says of one job."""

    def __init__(self, number: str, state: str, reason: str = "") -> None:
        """Keep the job's ID, its state as one word, and why it waits."""
        self.number = number
        # "CANCELLED by 1000", and "CANCELLED+" in a column too narrow
        self.state = state.split(" ", maxsplit=1)[0].rstrip("+")
        self.reason = reason

    @property
    def goes_on(self) -> bool:
        """Whether SLURM still has the job in its queue, or runs or ends it."""
        return self.state not in ENDED


def slurm_environment() -> Dict[str, str]:
    """Return the environment of SLURM's commands: without what changes their answers.

    A command that comes through ``ssh`` can lack the ``PATH`` of a login: a login shell gives it.
    """
    environment = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(("SBATCH_", "SQUEUE_", "SACCT_", "SCANCEL_", "SINFO_"))
    }
    if shutil.which("squeue") is None:
        # ValueError: a login that ends the shell, such as with exec, says nothing
        with contextlib.suppress(OSError, ValueError, subprocess.TimeoutExpired):
            said = subprocess.run(  # noqa: PLW1510 (without an answer, squeue isn't found)
                ["bash", "-lc", 'printf "\\n%s\\n%s\\n" "$PATH" "$SLURM_CONF"'],  # noqa: S607
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=COMMAND_S,
            ).stdout.decode("utf-8", "surrogateescape")
            path, conf = said.splitlines()[-2:]
            environment["PATH"] = path
            if conf:
                environment["SLURM_CONF"] = conf
    return environment


def run(
    command: Sequence[str],
    environment: Dict[str, str],
    seconds: float = COMMAND_S,
    folder: Optional[Path] = None,
) -> Tuple[int, str, str]:
    """Run a command of SLURM, and return its code and what it printed."""
    # Popen finds the program in this process's PATH, not in the environment given
    program = shutil.which(command[0], path=environment.get("PATH"))
    if program is None:
        raise SlurmError("{} isn't found on the login node".format(command[0]))  # noqa: EM103
    try:
        done = subprocess.run(  # noqa: PLW1510, S603 (the caller gives the argv)
            [program, *command[1:]],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment,
            cwd=None if folder is None else str(folder),
            timeout=seconds,
        )
    except subprocess.TimeoutExpired:
        raise SlurmError("{} gave no answer in {:g} s".format(command[0], seconds)) from None  # noqa: EM103
    except OSError as error:
        raise SlurmError("{}: {}".format(command[0], error)) from None  # noqa: EM103
    return (
        done.returncode,
        done.stdout.decode("utf-8", "replace"),
        done.stderr.decode("utf-8", "replace").strip(),
    )


def queue(names: Sequence[str], environment: Dict[str, str]) -> Dict[str, List[Job]]:
    """Return the jobs of each name that ``squeue`` shows, also those that have just ended.

    A line of one of these jobs that can't be read is no answer: without it, the job would seem to
    have left the queue.
    """
    jobs = {name: [] for name in names}  # type: Dict[str, List[Job]]
    if not names:
        return jobs
    wanted = ["-u", str(os.getuid()), "-n", ",".join(names)]
    code, out, err = run(["squeue", "-h", "-t", "all", *wanted, "-o", "%i|%T|%j|%r"], environment)
    if code != 0:
        raise SlurmError("squeue: {}".format(err or code))  # noqa: EM103
    for line in out.splitlines():
        fields = line.strip().split("|", 3)
        if len(fields) == 4 and fields[2] in jobs:  # noqa: PLR2004 (the four of the format)
            jobs[fields[2]].append(Job(fields[0], fields[1], fields[3]))
        elif "|" in line or "chpc-" in line:  # not the banner of a site's own squeue
            raise SlurmError("squeue: a line can't be read: {}".format(line))  # noqa: EM103
    return jobs


def goes_on(name: str, environment: Dict[str, str]) -> bool:
    """Return whether ``squeue`` shows a job of this name that hasn't ended."""
    return any(job.goes_on for job in queue([name], environment)[name])


def slurm_version(environment: Dict[str, str]) -> str:
    """Return the version of the cluster's SLURM, such as ``22.05.8``, or nothing when none is read.

    The controller's own: it decides how a job ended, and the commands can have another version. A
    cluster that doesn't show it leaves the version of the commands.
    """
    for command in (["scontrol", "show", "config"], ["sbatch", "--version"]):
        with contextlib.suppress(SlurmError):
            code, out, _ = run(command, environment, VERSION_S)
            pattern = r"^(?:SLURM_VERSION\s*=\s*|slurm(?:-\w+)?[\s-])(\d+\.\d+\.\d+)"
            found = re.search(pattern, out, re.MULTILINE)
            if code == 0 and found:
                return found.group(1)
    return ""


def too_old(version: str) -> bool:
    """Return whether SLURM is older than ``OLDEST``. A version that can't be read isn't."""
    return bool(version) and tuple(int(part) for part in version.split(".")) < OLDEST


def accounts(
    names: Sequence[str], since: float, environment: Dict[str, str]
) -> Tuple[str, Dict[str, List[Job]]]:
    """Return what ``sacct`` says of the jobs of each name, and whether it can say anything.

    ``ok``; ``disabled`` on a cluster without accounting; ``silent`` when it fails for now.
    """
    jobs = {name: [] for name in names}  # type: Dict[str, List[Job]]
    if not names:
        return "ok", jobs
    # a day before: the clocks of the machines can differ
    start = datetime.fromtimestamp(since - 86400).strftime("%Y-%m-%dT%H:%M:%S")  # noqa: DTZ006
    wanted = ["-u", str(os.getuid()), "--name", ",".join(names), "-S", start]
    try:
        code, out, err = run(
            ["sacct", "-X", "-n", "-P", *wanted, "-o", "JobID,JobName,State"], environment
        )
    except SlurmError:
        return "silent", jobs
    if code != 0:
        return ("disabled" if DISABLED in err else "silent"), jobs
    for line in out.splitlines():
        fields = line.strip().split("|")
        if len(fields) == 3 and fields[1] in jobs:  # noqa: PLR2004 (the three of the format)
            jobs[fields[1]].append(Job(fields[0], fields[2]))
    return "ok", jobs


def read(folder: Path, name: str) -> Optional[str]:
    """Return the text of a file of the run folder on one line, or ``None`` without it."""
    try:
        return " ".join((folder / name).read_bytes().decode("utf-8", "replace").split())
    except OSError:
        return None


def refresh(folder: Path) -> None:
    """Ask the file server what a folder holds now.

    NFS answers from this machine's memory: a file that a compute node wrote can be missing for more
    than a minute. ``statx`` can refuse that answer. Where it doesn't exist, as before glibc 2.28, a
    file made here has the same effect. Raise ``OSError`` when neither is possible.
    """
    try:
        statx = ctypes.CDLL(None, use_errno=True).statx
        # AT_FDCWD, AT_STATX_FORCE_SYNC and STATX_BASIC_STATS, then room for its struct
        got = statx(-100, os.fsencode(str(folder)), 0x2000, 0x7FF, ctypes.create_string_buffer(256))
    except (AttributeError, OSError, TypeError):
        got = -1
    if got != 0:
        probe = folder / ".chpc-refresh.{}.{}".format(os.uname().nodename, os.getpid())
        probe.touch()
        probe.unlink()


def refresh_results(folder: Path) -> None:
    """Ask the file server for the run's working folder, and for each folder in it."""
    refresh(folder)
    refresh(folder / "run")
    # from the top: a folder is refreshed before it is read
    for parent, names, _ in os.walk(str(folder / "run")):
        for name in names:
            # a run that goes on can remove a folder meanwhile
            with contextlib.suppress(FileNotFoundError):
                if not Path(parent, name).is_symlink():
                    refresh(Path(parent, name))


def put(folder: Path, name: str, text: str) -> None:
    """Write a file of the run folder beside, then move it."""
    beside = folder / "{}.{}.{}".format(name, os.uname().nodename, os.getpid())
    try:
        beside.write_text(text + "\n", "utf-8")
        beside.replace(folder / name)
    except OSError:
        with contextlib.suppress(OSError):
            beside.unlink()
        raise


def make(folder: Path, name: str, text: str) -> bool:
    """Make a file of the run folder with ``text``, if it doesn't exist: one maker only wins.

    The file system decides, also when this machine doesn't see the file yet. A file system without
    hard links gets the file, then its text.
    """
    beside = folder / "{}.{}.{}".format(name, os.uname().nodename, os.getpid())
    try:
        beside.write_text(text + "\n", "utf-8")
        try:
            os.link(str(beside), str(folder / name))
        except FileExistsError:
            return False
        except OSError:
            try:
                with (folder / name).open("x") as file:
                    file.write(text + "\n")
            except FileExistsError:
                return False
        return True
    finally:
        with contextlib.suppress(OSError):
            beside.unlink()


def owner(claim: Optional[str]) -> Optional[str]:
    """Return the ID of the job that has the claim, or ``None`` when no job has it."""
    words = (claim or "").split()
    return words[1] if len(words) > 1 and words[0] == "job" else None


def by_a_job(claim: Optional[str]) -> bool:
    """Return whether a job has the claim: its text can be late, or cut on a full disk."""
    return claim is not None and claim.split()[:1] not in (["cancel"], ["settled"])


def age(folder: Path, name: str) -> float:
    """Return how long ago a file of the run folder was made, 0 without it."""
    try:
        return time.time() - (folder / name).stat().st_mtime
    except OSError:
        return 0.0


def files(folder: Path) -> Dict[str, Any]:
    """Return what the files of a run folder say."""
    with contextlib.suppress(OSError):  # such as on a full disk: the files that it shows, then
        refresh(folder)
    found = {
        name: read(folder, name)
        for name in ("slurm", "state", "exit_code", "claim", "holder", "taken_over", "slurm_end")
    }  # type: Dict[str, Any]
    found["why"] = read(folder, "cannot_start")
    found["asked"] = (folder / "cancel_requested").exists()
    # a launch can take the late answer of sbatch for a refusal: the job that it left has the claim
    found["launched"] = (folder / "launched").exists() or by_a_job(found["claim"])
    found.update(job=None, reason=None, accounting="ok", full=None)
    found["late"] = age(folder, "left_queue") > LATE_S
    if found["slurm_end"]:  # else squeue must say first that the job is gone
        use_noted_end(folder, found)
    return found


def use_noted_end(folder: Path, found: Dict[str, Any]) -> None:
    """Take the end that watch.py noted, once no ``exit_code`` can come.

    The job was killed while watch.py ended what the command had left.
    """
    if found["exit_code"] is None and found["late"] and by_a_job(found["claim"]):
        found["exit_code"] = read(folder, "command_ended")


def needs_slurm(run_files: Dict[str, Any]) -> bool:
    """Return whether the folder's files leave the run's state to SLURM.

    ``exit_code`` says it all, unless SLURM ended the run, or something killed it without a word.
    """
    if not run_files["slurm"] or not run_files["launched"] or run_files["slurm_end"]:
        return False
    if run_files["exit_code"] is None:
        return run_files["claim"] is None or by_a_job(run_files["claim"])
    code, _, cause = run_files["exit_code"].partition(" ")
    return bool(cause == "slurm" or (cause == "-" and code in (str(KILLED), str(TERMINATED))))


def states(folders: Sequence[Path]) -> None:
    """Print what the files of each folder and SLURM say, a line of JSON per folder.

    ``squeue`` comes before the files: a run that ends meanwhile has its files by then, or its job
    is still shown.
    """
    runs = {folder: files(folder) for folder in folders if folder.is_dir()}
    asked = [folder for folder, found in runs.items() if needs_slurm(found)]
    if asked:
        environment = slurm_environment()
        jobs = queue([runs[folder]["slurm"] for folder in asked], environment)
        for folder in asked:
            name = runs[folder]["slurm"]
            # a folder removed meanwhile keeps what was read
            runs[folder] = files(folder) if folder.is_dir() else runs[folder]
            look_at_queue(folder, runs[folder], jobs[name])
        silent = [
            folder for folder in asked if runs[folder]["job"] is None and needs_slurm(runs[folder])
        ]
        since = min((time.time() - age(folder, "launched") for folder in silent), default=0.0)
        said, ended = accounts([runs[folder]["slurm"] for folder in silent], since, environment)
        for folder in silent:
            runs[folder]["accounting"] = said
            note_end(folder, runs[folder], ended[runs[folder]["slurm"]])
        for folder in asked:
            settle(folder, runs[folder])
    for folder in folders:
        sys.stdout.write(json.dumps(runs.get(folder)) + "\n")


def look_at_queue(folder: Path, found: Dict[str, Any], jobs: List[Job]) -> None:
    """Add what ``squeue`` says of the run's jobs, and how long ago the last one left it."""
    mine = owner(found["claim"])
    shown = sorted((job for job in jobs if job.goes_on), key=lambda job: job.number != mine)
    left = folder / "left_queue"
    if shown:
        found["job"], found["reason"] = shown[0].state, shown[0].reason
        with contextlib.suppress(OSError):
            left.unlink()
        return
    if found["claim"] is None:
        found["late"] = age(folder, "launched") > LATE_S
    else:
        with contextlib.suppress(OSError):
            if not left.exists():
                left.touch()
                # this machine's clock, which reads it, not the file server's
                now = time.time()
                os.utime(str(left), (now, now))
        found["late"] = age(folder, "left_queue") > LATE_S
        use_noted_end(folder, found)
    note_end(folder, found, jobs)


def note_end(folder: Path, found: Dict[str, Any], jobs: List[Job]) -> None:
    """Keep the end that SLURM gives the run's job: later, SLURM forgets the job.

    A canceled run without an ``exit_code`` shows as canceled: its end isn't kept, so that every
    computer shows the same.
    """
    if found["asked"] and found["exit_code"] is None and found["claim"] is not None:
        return
    mine = owner(found["claim"])
    ended = [job for job in jobs if not job.goes_on and mine in (None, job.number)]
    if ended:
        found["slurm_end"] = ended[-1].state
        if found["claim"] is not None:
            with contextlib.suppress(OSError):
                put(folder, "slurm_end", ended[-1].state)


def settle(folder: Path, found: Dict[str, Any]) -> None:
    """Make the claim of a run whose every job has ended before it: the command never starts."""
    if found["claim"] is not None or found["job"] is not None or not found["slurm_end"]:
        return
    if found["exit_code"] is not None:
        return
    text = "settled {}".format(found["slurm_end"])
    try:
        won = make(folder, "claim", text)
    except OSError as error:
        # such as on a full disk, which can have kept the job from its claim too. Without one, this
        # end isn't final
        found["full"] = str(error)
        return
    if won:
        found["claim"] = text
    else:
        # a job has it, and this machine didn't see it: the next check reads what it did
        found["slurm_end"] = None
        found["job"] = "RUNNING"


def refuse(folder: Path, size: int, why: str) -> int:
    """Say why the run isn't submitted, also in ``cannot_start`` for the other computers."""
    text = " ".join(why.split())
    with contextlib.suppress(OSError), (folder / "cannot_start").open("r+b") as file:
        file.write(text.encode("utf-8")[:size].ljust(size))
    sys.stderr.write(text + "\n")
    return EXIT_NOT_STARTED


def launch(folder: Path, seconds: float, size: int) -> int:  # noqa: PLR0911 (a return per refusal)
    """Submit the run, unless it was submitted, canceled or claimed, or SLURM is too old.

    ``launched`` comes before ``sbatch``: an ``sbatch`` without an answer leaves it, and the check
    then looks for the job by its name.
    """
    launched = folder / "launched"
    if not (folder / "slurm").exists():
        sys.stderr.write(OTHER_KIND + "\n")
        return EXIT_NOT_STARTED
    if launched.exists() or by_a_job(read(folder, "claim")):
        sys.stderr.write("The run has started already.\n")
        return EXIT_STARTED
    if (folder / "cancel_requested").exists() or (folder / "claim").exists():
        sys.stderr.write("The run was canceled: it isn't started.\n")
        return EXIT_NOT_STARTED
    with contextlib.suppress(OSError), (folder / "cannot_start").open("r+b") as file:
        file.write(b" " * size)
    environment = slurm_environment()
    name = read(folder, "slurm") or ""
    try:
        if goes_on(name, environment):
            launched.touch()  # an earlier sbatch, whose answer was an error, made it
            return 0
        version = slurm_version(environment)
        if too_old(version):
            needed = "{}.{}.{}".format(*OLDEST)
            why = "SLURM {} is too old: ComposeUI HPC needs {} or newer.".format(version, needed)
            return refuse(folder, size, why)
        launched.touch()
        # on the disk before the job: a run isn't submitted twice after a power cut
        for path in (launched, folder):
            opened = os.open(str(path), os.O_RDONLY)
            try:
                os.fsync(opened)
            finally:
                os.close(opened)
    except (SlurmError, OSError) as error:
        with contextlib.suppress(OSError):
            launched.unlink()
        return refuse(folder, size, "The run couldn't be submitted: {}".format(error))
    return submit(folder, name, environment, seconds, size)


def submit_environment(environment: Dict[str, str], options: Sequence[str]) -> Dict[str, str]:
    """Return the environment of ``sbatch``: the user's own defaults that no option gives."""
    given = dict(environment)
    names = {option.split("=")[0] for option in options}
    for default in DEFAULTS:
        value = os.environ.get("SBATCH_" + default)
        if value and "--" + default.lower() not in names:
            given["SBATCH_" + default] = value
    return given


def submit(folder: Path, name: str, environment: Dict[str, str], seconds: float, size: int) -> int:
    """Run ``sbatch`` in the run folder, and tell a refusal from no answer."""
    script = (folder / "run.sh").read_text("utf-8", "replace")
    mark = "#SBATCH "
    options = [line[len(mark) :] for line in script.splitlines() if line.startswith(mark)]
    given = submit_environment(environment, options)
    try:
        code, out, err = run(["sbatch", "--parsable", "run.sh"], given, seconds, folder)
        unsure = code != 0 and any(words in err for words in NO_ANSWER)
    except SlurmError as error:
        code, out, err, unsure = 1, "", str(error), True
    if code == 0:
        number = out.strip().splitlines()[-1].split(";")[0] if out.strip() else ""
        with contextlib.suppress(OSError):
            put(folder, "launched", number)
        if number and (folder / "cancel_requested").exists():
            with contextlib.suppress(SlurmError):  # the claim of the cancel is enough
                run(["scancel", number], environment)
        return 0
    with contextlib.suppress(SlurmError):
        if goes_on(name, environment):
            return 0
    if unsure:
        sys.stderr.write(
            "SLURM gave no answer, and the run may be submitted: the next check looks for it. "
            "{}\n".format(err)
        )
        return EXIT_NOT_STARTED
    (folder / "launched").unlink()
    return refuse(folder, size, "SLURM refuses the run: {}".format(err or code))


def submitted(found: Dict[str, Any]) -> bool:
    """Return whether SLURM can have a job of the run, also after what looked like a refusal."""
    return bool(found["launched"] or found["why"])


def cancel(folder: Path, grace: float, after: float) -> int:
    """End the run: its command gets one ``TERM``, then the whole job ``KILL`` after the grace.

    With the claim, the command never starts, and its jobs only leave the queue. A run whose job has
    ended stays as it is, unless nobody can say how it ended. On a full disk, which can refuse the
    mark and the claim, the jobs end all the same, and the cancel fails: the user cancels again.
    """
    found = files(folder)
    if found["exit_code"] is not None and not (needs_slurm(found) and found["late"]):
        return 0
    if not found["slurm"]:
        sys.stderr.write(OTHER_KIND + "\n")
        return 1
    environment = slurm_environment()
    name = found["slurm"]
    if has_ended(folder, found, environment):
        return 0
    refused = None  # type: Optional[OSError]
    try:
        (folder / "cancel_requested").touch()
        if found["claim"] is None:
            make(folder, "claim", "cancel")
    except OSError as error:
        refused = error
    code = 0
    if found["claim"] is not None or submitted(found):
        code = end_jobs(folder, name, environment, grace, after)
    if refused is not None:
        raise refused
    return code


def has_ended(folder: Path, found: Dict[str, Any], environment: Dict[str, str]) -> bool:
    """Return whether the run has an end that a cancel leaves as it is, and end a doubt on it."""
    name = found["slurm"]
    jobs = queue([name], environment)[name] if by_a_job(found["claim"]) else []
    if by_a_job(found["claim"]) and not any(job.goes_on for job in jobs):
        use_noted_end(folder, found)
        if found["exit_code"] is None:
            return bool(found["slurm_end"]) or not found["late"]
        note_end(folder, found, jobs)
        end_doubt(folder, found, environment)
    return found["exit_code"] is not None


def end_doubt(folder: Path, found: Dict[str, Any], environment: Dict[str, str]) -> None:
    """Call a run canceled when its command has ended, and SLURM no longer knows why it ended it.

    Raise ``SlurmError`` when the accounts give no answer now: they can still know.
    """
    if not needs_slurm(found):
        return
    name = found["slurm"]
    said, ended = accounts([name], time.time() - age(folder, "launched"), environment)
    if said == "silent":
        msg = "SLURM's accounts gave no answer: cancel the run again later."
        raise SlurmError(msg)
    mine = owner(found["claim"])
    # the accounts can show for ever as running a job whose end they lost
    known = any(not job.goes_on and mine in (None, job.number) for job in ended[name])
    if said == "ok" and not known:
        (folder / "cancel_requested").touch()
        # not in the place of an end that a check has just kept
        make(folder, "slurm_end", "CANCELLED")


def end_jobs(  # noqa: C901 (what to do with a job, in one loop)
    folder: Path, name: str, environment: Dict[str, str], grace: float, after: float
) -> int:
    """End each job of the run that ``squeue`` shows, and return once none is left there."""
    told = {}  # type: Dict[str, float]
    killed = False
    until = time.monotonic() + grace + after
    pause = 0.1
    while True:
        # read again each time: it can be late, and tells which job computes
        with contextlib.suppress(OSError):
            refresh(folder)
        claim = read(folder, "claim")
        shown = [job for job in queue([name], environment)[name] if job.goes_on]
        if not shown:
            break
        for job in shown:
            computes = by_a_job(claim) and owner(claim) in (None, job.number)
            now = time.monotonic()
            if job.state == "COMPLETING":
                # SLURM ends it already. Its epilog can take long after the end of the run
                if len(shown) == 1 and read(folder, "exit_code") is not None:
                    return 0
            elif job.number not in told:
                # to run.sh alone, which has watch.py send the command its one TERM. Without an
                # answer, it is sent again: watch.py takes the first only. SLURM refuses this signal
                # to a job that it queued again or suspended: a plain scancel ends it, KILL included
                stands = job.state in {"PENDING", "SUSPENDED"}
                gently = ["--batch", "--signal=USR1"] if computes and not stands else []
                if run(["scancel", *gently, job.number], environment)[0] == 0:
                    told[job.number] = time.monotonic()
                    killed = killed or (computes and stands)
            elif computes and not killed and now - told[job.number] >= grace:
                asked = run(["scancel", "--signal=KILL", job.number], environment)
                killed = asked[0] == 0
        if time.monotonic() >= until:
            sys.stderr.write("SLURM still ends the job of the run: cancel it again later.\n")
            return 1
        time.sleep(pause)
        pause = min(pause * 1.5, 3.0)
    if killed:
        with contextlib.suppress(OSError):
            refresh(folder)
        # the command can have ended before KILL, which came while watch.py ended what it left
        end = read(folder, "command_ended") or "{} cancel".format(KILLED)
        if make(folder, "exit_code", end):
            put(folder, "state", "ended")
    return 0


def shows(folder: Path) -> bool:
    """Return whether ``squeue`` shows a job of the run."""
    with contextlib.suppress(OSError):  # who asks looks for exit_code next
        refresh(folder)
    return goes_on(read(folder, "slurm") or "", slurm_environment())


def over(folder: Path) -> bool:
    """Return whether the run can't go on: its folder can then be removed.

    A run that was submitted, and that nobody claimed, can still start: a cancel claims it. With the
    claim of a cancel or of a check, no job starts the command: one that a cut cancel left in the
    queue leaves it.
    """
    found = files(folder)
    if found["exit_code"] is not None:
        return True
    if found["claim"] is not None and not by_a_job(found["claim"]):
        with contextlib.suppress(SlurmError):  # the job ends at once if it starts
            environment = slurm_environment()
            for job in queue([found["slurm"]], environment)[found["slurm"]]:
                if job.goes_on:
                    run(["scancel", job.number], environment)
        return True
    if found["launched"] and found["claim"] is None:
        return False
    return not submitted(found) or not shows(folder)


def node_cores(partition: str, environment: Dict[str, str]) -> int:
    """Return the most cores of a node of the partition, or of the cluster without one."""
    chosen = ["-p", partition] if partition else []
    # a line per node: a line for several nodes would add a + to the count of the smallest
    code, out, err = run(["sinfo", "-h", "-N", *chosen, "-o", "%c"], environment)
    counts = [int(word) for word in out.split() if word.isdigit()]
    if code != 0 or not counts:
        raise SlurmError("sinfo: {}".format(err or "it shows no node"))  # noqa: EM103
    return max(counts)


def check(partition: str, options: Sequence[str]) -> None:
    """Print whether SLURM would take a run with these options, and what its nodes have."""
    environment = slurm_environment()
    path = environment.get("PATH")
    tools = ("sbatch", "squeue", "scancel", "sinfo", "sacct")
    found = {
        "missing": [tool for tool in tools if shutil.which(tool, path=path) is None],
        "version": "",
        "too_old": False,
        "partitions": [],
        "refused": None,
        "cores": None,
        "accounting": "ok",
    }  # type: Dict[str, Any]
    if not found["missing"]:
        found["version"] = slurm_version(environment)
        found["too_old"] = too_old(found["version"])
        code, out, err = run(["sinfo", "-h", "-o", "%R"], environment)
        if code != 0:
            raise SlurmError("sinfo: {}".format(err or code))  # noqa: EM103
        found["partitions"] = sorted(set(out.split()))
        given = submit_environment(environment, options)
        code, out, err = run(
            ["sbatch", "--test-only", *options, "--time=1", "--wrap", "true"], given
        )
        found["refused"] = None if code == 0 else err or out.strip() or str(code)
        with contextlib.suppress(SlurmError):  # a partition that doesn't exist
            found["cores"] = node_cores(partition, environment)
        found["accounting"] = accounts(["chpc-check"], time.time(), environment)[0]
    sys.stdout.write(json.dumps(found) + "\n")


def main(args: Sequence[str]) -> int:  # noqa: PLR0911 (a return per mode)
    """Run the mode that the arguments name."""
    os.umask(0o077)
    mode, folder = args[0], Path(args[1])
    try:
        if mode == "cores":
            sys.stdout.write("{}\n".format(node_cores(args[1], slurm_environment())))
            return 0
        if mode == "check":
            check(args[1], args[2:])
            return 0
        if mode == "launch":
            return launch(folder, float(args[2]), int(args[3]))
        if mode == "states":
            states([Path(name) for name in args[1:]])
            return 0
        if mode == "refresh":
            refresh_results(folder)
            return 0
        if mode == "cancel":
            return cancel(folder, float(args[2]), float(args[3]))
        going_on = shows(folder) if mode == "shown" else not over(folder)
    except (SlurmError, OSError) as error:
        sys.stderr.write("{}\n".format(error))
        return 1
    return EXIT_GOES_ON if going_on else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
