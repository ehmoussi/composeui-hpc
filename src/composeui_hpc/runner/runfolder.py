"""The run folder on a Linux machine or a cluster: ``request.json``, ``run.sh``, its creation.

The run folder is the authority on a run (ROADMAP §10). ``run.sh`` writes the files that the
provider reads: ``boot_id``, ``pid``, ``state``, ``command_ended``, ``exit_code``,
``cancel_requested``, ``canceled``, ``time_limit_reached`` and ``out_of_memory``. ``holder`` names
the computer that holds the run, ``taken_over`` the app that took it over, and ``retrieved`` what
was retrieved, and by which computer. ``cannot_start`` says why the last launch failed.
``watch.py`` runs the command (``watch_remote``), and writes its pid in ``watch_pid``. ``term_sent``
says that what goes on in the run got its ``TERM``, and ``term_sending`` that it was about to.
"""

from __future__ import annotations

import enum
import io
import math
import re
import shlex
import tarfile
import time
from datetime import datetime, timedelta
from importlib import resources
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Optional

import attrs

from composeui_hpc.runner.model import (
    WORKING_FOLDER,
    Attempt,
    EarlierInput,
    MemoryCap,
    attempt_name,
)
from composeui_hpc.runner.serialization import FORMAT_VERSION, to_versioned_json
from composeui_hpc.runner.slurm import cluster_options
from composeui_hpc.runner.watch_remote import SLURM

if TYPE_CHECKING:
    from collections.abc import Mapping

    from composeui_hpc.runner.model import Environment, Slurm
    from composeui_hpc.runner.transport import Transport

LOG = PurePosixPath("log")
"""The run's log, in its working folder ``run/``: the command's output, as ``run.sh`` writes it.

A retrieval brings it with the other files of ``run/``, to the same name.
"""

KILL_AFTER_S = 30
"""The grace between ``TERM`` and ``KILL`` when the time limit is reached."""

FREES_LAUNCHED = 'rm -f "$chpc_dir/launched"'
"""What ``run.sh`` does when it can't write its ``pid``, instead of running the command.

A ``run.sh`` of version 0.1.0 doesn't hold it: it runs the command even without a ``pid``.
"""

CANNOT_START = "cannot_start"
"""The file of the run folder that says why the last launch failed: blanks when it didn't.

It is made with the folder, ``CANNOT_START_SIZE`` bytes long, then written in place: a disk that is
full since has no room for a new file.
"""

CANNOT_START_SIZE = 1024
"""The size of ``cannot_start``, in bytes: a longer text is cut."""

EXIT_NO_RUN_FOLDER = 90
"""The exit code that ``run.sh`` writes when it can't enter the run's working folder."""

EXIT_CANCELED_BEFORE_START = 143
"""The exit code that ``run.sh`` writes when it is canceled before the command starts.

It is the code of a command ended by ``TERM``, as when the cancel reaches the command.
"""

EXIT_EARLIER_INPUT = 91
"""The exit code that ``run.sh`` writes when an input from an earlier run can't be copied."""

EXIT_SETUP = 92
"""The exit code that ``run.sh`` writes when a setup line of the environment ends it."""

EXIT_TIME_LIMIT = 124
"""The exit code of a run that its time limit ended, whatever the command's: ``timeout``'s."""

REQUEST_FORMAT = FORMAT_VERSION + 4
"""The newest format of ``request.json``.

2 adds the request's ``label`` and ``input_paths``; 3 its ``earlier_inputs`` and
``keep_on_machine``; 4 the ``allowed_cores`` of its resources; 5 is a run of a SLURM
cluster. A request is written in the oldest format that holds the fields it sets, so that an older
version reads it.
"""

EARLIER = PurePosixPath("earlier")
"""The run folder's copies of the inputs from earlier runs, under each earlier folder's name."""

# the formats of request.json that this version reads, as grep -E matches them: "1|2|3|4|5"
FORMAT_CHOICE = "|".join(map(str, range(FORMAT_VERSION, REQUEST_FORMAT + 1)))

# chpc_lives <pid>: whether the process goes on. A zombie has ended: its parent, or a container
# without an init, may never reap it. The state follows the command's name, in parentheses. A
# process whose main thread has ended is in state Z too, while its other threads compute: it has
# more than one thread, the 18th field from the state.
LIVES = r"""chpc_lives() {
  chpc_stat=; { read -r chpc_stat < "/proc/$1/stat"; } 2>/dev/null
  case ${chpc_stat##*) } in
    ''|X*) return 1 ;;
    Z*) set -- ${chpc_stat##*) }; [ "${18}" -gt 1 ] ;;
  esac
}
"""

# chpc_goes_on <session>: whether the session holds a process that goes on.
# chpc_alive <folder> <pid>: whether the run's session goes on. A pid isn't an identity alone:
# Linux gives a pid again only once no session holds it as its ID. So the process <pid>, if
# any, must be the folder's run.sh; without it, the session is the run's if it holds a process,
# as when run.sh alone was killed. Another computer can name the same folder by another path,
# such as through a link: the files are compared too. The caller checks boot_id and that pid is a
# number first.
ALIVE = (
    LIVES
    + r"""chpc_goes_on() {
  for chpc_s in $(pgrep -s "$1"); do
    if chpc_lives "$chpc_s"; then return 0; fi
  done
  return 1
}
chpc_alive() {
  if chpc_lives "$2"; then
    chpc_script=$(tr '\0' '\n' < "/proc/$2/cmdline" 2>/dev/null | sed -n 2p)
    [ "$chpc_script" = "$1/run.sh" ] || [ "$chpc_script" -ef "$1/run.sh" ]
  else
    chpc_goes_on "$2"
  fi
}
"""
)

# chpc_start_died <folder>: whether the run's start died before the command, so that the run can be
# launched again. The launch holds a lock on launched, which run.sh inherits and closes with its
# pid written: the kernel frees it when they die, killed or by a reboot. launched holds the
# machine's name: an empty one was made by an older version, which locks nothing, or is being made
# on a file system without hard links. With another name, the lock can be held unseen, on another
# node of a cluster that shares the folder. A run.sh without FREES_LAUNCHED can have run the
# command without a pid. pid is read last: run.sh frees the lock after it wrote it. Any doubt, such
# as a flock that fails, says that the start goes on.
START_DIED = rf"""chpc_start_died() {{
  [ -s "$1/launched" ] && [ "$(cat "$1/launched")" = "$(uname -n)" ] &&
    grep -qF {shlex.quote(FREES_LAUNCHED)} "$1/run.sh" 2>/dev/null &&
    (flock -n -s 8) 2>/dev/null 8< "$1/launched" && [ ! -e "$1/pid" ]
}}
"""

# chpc_sync <path>...: put files and folders on the disk, so that a power cut keeps them. The sync
# of coreutils before 8.24 refuses -d: python3, which the bookings need too, then does it.
SYNC = r"""chpc_sync() {
  sync -d "$@" 2>/dev/null || python3 -c 'import os, sys
[os.fsync(os.open(path, os.O_RDONLY)) for path in sys.argv[1:]]' "$@" 2>/dev/null
}
"""

# chpc_slurm_over <folder>: whether a run of a SLURM cluster without an exit_code is over. A cancel
# or a check has its claim: its command never starts. Or its job left squeue long ago. This asks
# SLURM nothing: a compute node can lack its commands.
_SLURM_OVER = r"""chpc_slurm_over() {
  case $(cat "$1/claim" 2>/dev/null) in cancel*|settled*) return 0;; esac
  [ -n "$(find "$1/left_queue" -mmin +1 2>/dev/null)" ]
}
"""

EARLIER_GONE = 92
"""``chpc_earlier``'s code when the earlier run folder is gone: no code of ``sh`` itself."""

# chpc_earlier <earlier folder> <path>: whether <path> of the earlier run can be copied, or why
# not, on standard error. The earlier run has ended: exit_code is written, or its session is
# gone, as after a reboot. No part of run/<path> is a link, and no link in it is absolute or
# leads out of it: the copy, which keeps links as links, would then share the earlier run's
# files, which a copy is meant to keep unchanged. It returns EARLIER_GONE when the folder is
# gone. Its variables start with chpc_, as run.sh's do. Needs ALIVE.
EARLIER_CHECK = (
    ALIVE
    + _SLURM_OVER
    + rf"""chpc_earlier() {{
  chpc_e=$1; chpc_p=$2; chpc_n=${{1##*/}}
  [ -d "$chpc_e" ] || {{
    echo "The earlier run $chpc_n is no longer on the machine." >&2; return {EARLIER_GONE}; }}
  grep -qxE '  "format_version": ({FORMAT_CHOICE}),' "$chpc_e/request.json" 2>/dev/null || {{
    echo "The folder $chpc_e is no run of this version." >&2; return 1; }}
  if [ -e "$chpc_e/slurm" ]; then
    [ -e "$chpc_e/exit_code" ] || chpc_slurm_over "$chpc_e" || {{
      echo "The earlier run $chpc_n hasn't ended: wait for its end." >&2; return 1; }}
  elif [ ! -e "$chpc_e/exit_code" ]; then
    chpc_pid=$(cat "$chpc_e/pid" 2>/dev/null) || {{
      echo "The earlier run $chpc_n hasn't run." >&2; return 1; }}
    case $chpc_pid in ''|0|*[!0-9]*) ;; *)
      if [ "$(cat "$chpc_e/boot_id" 2>/dev/null)" = "$(cat /proc/sys/kernel/random/boot_id)" ] &&
        chpc_alive "$chpc_e" "$chpc_pid"; then
        echo "The earlier run $chpc_n goes on: wait for its end." >&2; return 1
      fi
    esac
  fi
  chpc_q=$chpc_e/run; chpc_r=$chpc_p
  while :; do
    chpc_q=$chpc_q/${{chpc_r%%/*}}
    [ ! -L "$chpc_q" ] || {{
      echo "$chpc_p of the earlier run $chpc_n goes through a link." >&2; return 1; }}
    [ "${{chpc_r#*/}}" != "$chpc_r" ] || break
    chpc_r=${{chpc_r#*/}}
  done
  [ -e "$chpc_q" ] || {{ echo "The earlier run $chpc_n has no $chpc_p." >&2; return 1; }}
  chpc_t=$(realpath -- "$chpc_q") || return 1
  chpc_out=$(find "$chpc_q" -type l -exec sh -c 't=$1; shift; for l do
    case "$(readlink -- "$l")" in /*) printf "%s\n" "$l"; exit;; esac
    case "$(realpath -m -- "$l")/" in "$t"/*) ;; *) printf "%s\n" "$l"; exit;; esac
  done' sh "$chpc_t" {{}} +)
  [ -z "$chpc_out" ] || {{
    echo "$chpc_p of the earlier run $chpc_n holds a link that is absolute or leads out of it:" \
      "${{chpc_out#"$chpc_e/run/"}}" >&2
    return 1; }}
}}
"""
)

# chpc_end_left <tenths>: end what the command and the setup lines left in run.sh's session, which
# would compute beside the next run once exit_code has freed the cores. They have 1 s to end alone,
# as a tee that writes its last lines does, then get TERM, and KILL <tenths> after the command's
# end. After a time limit or a cancel, that is as long as the command itself has: a solver under a
# shell, which ends at once, saves its results meanwhile. The waits count tenths of a second. A
# cancel that comes once run.sh was killed reads in term_sent that they got TERM. watch.py removes
# term_sending and term_sent as the command ends. Here, they mean that it was killed: the command
# got its TERM, or may have. It has as long to save its results, then gets KILL, or a TERM first
# when it may have got none. A process that KILL can't end, such as on a file system that doesn't
# answer, holds the run back for 5 s more only.
_END_LEFT = (
    LIVES
    + r"""chpc_left() {
  chpc_pids=; chpc_count=0
  for chpc_p in $(pgrep -s "$$"); do
    if [ "$chpc_p" != "$$" ] && chpc_lives "$chpc_p"; then
      chpc_pids="$chpc_pids $chpc_p"; chpc_count=$((chpc_count + 1))
    fi
  done
  [ -n "$chpc_pids" ]
}
chpc_end_left() {
  chpc_n=0; chpc_alone=10
  if [ -e "$chpc_dir/term_sending" ] || [ -e "$chpc_dir/term_sent" ]; then chpc_alone=$1; fi
  while chpc_left && [ "$chpc_n" -lt "$chpc_alone" ]; do chpc_n=$((chpc_n + 1)); sleep 0.1; done
  [ -n "$chpc_pids" ] || return 0
  [ "$chpc_count" -eq 1 ] && chpc_what="1 process" || chpc_what="$chpc_count processes"
  echo "The run left $chpc_what in the background: ended with it, to free its cores."
  if [ ! -e "$chpc_dir/term_sent" ]; then
    touch "$chpc_dir/term_sending" 2>/dev/null || :
    for chpc_p in $chpc_pids; do
      kill -TERM "$chpc_p" 2>/dev/null || :
    done
    touch "$chpc_dir/term_sent" 2>/dev/null || :
    [ "$chpc_alone" -eq 10 ] || chpc_n=0
  fi
  while chpc_left && [ "$chpc_n" -lt "$1" ]; do chpc_n=$((chpc_n + 1)); sleep 0.1; done
  while [ -n "$chpc_pids" ] && [ "$chpc_n" -lt $(($1 + 50)) ]; do
    kill -KILL $chpc_pids 2>/dev/null || :
    chpc_n=$((chpc_n + 1)); sleep 0.1; chpc_left || :
  done
  return 0
}
"""
)

# chpc_setup_ended <code>: end the run when a setup line ended run.sh, by an exit or by failing
# under its own set -e. The command never started. The run's exit code isn't the line's, which the
# log gives: it could be one that means another end, such as 124, the time limit. The lines could
# also have ended run.sh before it read a cancel that found no pid.
_SETUP_ENDED = (
    r"""chpc_setup_ended() {
  [ -n "$chpc_setup" ] || return 0
  set +eu; unset IFS
  echo "The environment's setup lines ended the run (exit code $1): the command never started."
  [ ! -e "$chpc_dir/cancel_requested" ] || chpc_cancel=1
"""
    f"  chpc_finish {EXIT_SETUP}\n}}\n"
)

# A trapped signal interrupts wait, which then gives the signal's code: wait again until the child
# has ended. The shell can reap it during the handler's own commands: kill fails then, and only one
# more wait gives its code. 127 says that the shell has forgotten the child, as bash does once a
# wait gave its code: that code is the right one.
_WAIT = (
    "chpc_wait() {",
    '  wait "$chpc_child"; chpc_code=$?',
    '  while kill -0 "$chpc_child" 2>/dev/null; do wait "$chpc_child"; chpc_code=$?; done',
    '  wait "$chpc_child" 2>/dev/null; chpc_again=$?',
    '  [ "$chpc_again" -eq 127 ] || chpc_code=$chpc_again',
    "}",
)

WATCH = "watch.py"
"""The script of the run folder that runs the command, and ends it (``watch_remote``)."""

_WATCH_SCRIPT = (resources.files("composeui_hpc.runner") / "watch_remote.py").read_bytes()

_EXIT_EXISTS = 3  # the exit code of the creation command when the folder exists
_EXIT_REFUSED = 4  # and when the attempt must not be made: the reason is on standard error
_UNIT_NAME = re.compile(r"[A-Za-z0-9_.-]+")
# a systemd-run that waits on a user bus that doesn't answer must not hold the run back
_MEMORY_PROBE_S = 10
NO_MEMORY_LIMIT = 3
"""The exit code of ``MEMORY_PROBE`` in a scope whose memory nothing limits."""

# In cgroup v1, or without the memory controller given to the account, systemd-run succeeds and
# limits nothing: only the scope's own limit tells. In cgroup v1, root alone gets one. Another
# account's scope has no memory cgroup: its processes stay in one above, whose path isn't the
# scope's, and whose limit isn't the run's. No limit reads there as a number near 2^63. systemd
# itself uses /sys/fs/cgroup. No ${...} here: systemd-run can expand it in its arguments.
MEMORY_PROBE = f"""p=$(sed -n "s/^0:://p" /proc/self/cgroup)
[ -n "$p" ] && read -r v < "/sys/fs/cgroup$p/memory.max" && [ "$v" != max ] && exit 0
s=$(sed -n "s/^[0-9]*:name=systemd://p" /proc/self/cgroup)
m=$(sed -n "s/^[0-9]*:memory://p" /proc/self/cgroup)
[ -n "$m" ] && [ "$m" = "$s" ] && read -r v < "/sys/fs/cgroup/memory$m/memory.limit_in_bytes" &&
  [ "$v" -lt 9000000000000000000 ] && exit 0
echo "systemd-run works, but sets no memory limit here."; exit {NO_MEMORY_LIMIT}"""
"""The script that ``systemd-run`` runs to check that its scope has a memory limit."""

#: the tries of rmdir on the run's cgroup, 0.1 s apart, once its command has ended
_CGROUP_TRIES = 30


class FolderState(enum.Enum):
    """The ``state`` file of a run folder: sent, running, then ended.

    Its format is the format version of the folder's ``request.json``.
    """

    sent = "sent"
    running = "running"
    ended = "ended"


@attrs.frozen
class RequestFile:
    """What ``request.json`` holds: the attempt, and the computer that started it.

    The run's cores are in its ``cores`` file, written when they are booked.
    """

    attempt: Attempt
    computer: str


def request_format(request_file: RequestFile, *, slurm: bool = False) -> int:
    """Return the format to write ``request_file`` in: the oldest that holds what it uses.

    An older version can't follow or cancel the run of a SLURM cluster: it leaves the folder alone.
    """
    if slurm:
        return FORMAT_VERSION + 4
    request = request_file.attempt.request
    if request.resources.allowed_cores is not None:
        return FORMAT_VERSION + 3
    if request.earlier_inputs or request.keep_on_machine:
        return FORMAT_VERSION + 2
    if request.label is not None or request.input_paths is not None:
        return FORMAT_VERSION + 1
    return FORMAT_VERSION


def earlier_path(attempt: Attempt, earlier: EarlierInput) -> PurePosixPath:
    """Return where an input from an earlier run is on the machine, once ``attempt`` starts.

    It is in ``earlier/<earlier run folder's name>/`` of the attempt's folder, at its path in
    the earlier run's working folder: ``results/base`` of ``plate-20261213-142501-3f9a2c7e``
    is at ``earlier/plate-20261213-142501-3f9a2c7e/results/base``. ``run.sh`` copies it there
    before the command starts.
    """
    return attempt.folder / EARLIER / earlier.folder.name / earlier.path


@attrs.frozen
class Retrieval:
    """One retrieval of a run's results: the computer, its time, the files now in place.

    The names are relative to the run's working folder, ``run/``.
    """

    computer: str
    retrieved_at: datetime
    files: tuple[PurePosixPath, ...]


@attrs.frozen
class RetrievedFile:
    """What ``retrieved`` holds: each retrieval of the run's results, the oldest first."""

    retrievals: tuple[Retrieval, ...] = ()


class RunFolderError(Exception):
    """The run folder couldn't be made on the machine, or the attempt must not start there."""


class RunFolderExistsError(RunFolderError):
    """A run folder with this name exists already: draw a new run ID and try again."""


class AttemptRefusedError(RunFolderError):
    """The machine has space for the run folder, but the attempt must not start there."""


def run_script(
    request_file: RequestFile,
    environment: Environment,
    tmpdir: PurePosixPath,
    *,
    memory_cgroup: Optional[PurePosixPath] = None,
) -> str:
    """Return the text of ``run.sh``, the wrapper that runs the attempt's command under its caps.

    The command runs in the folder's ``run/``, with its output in ``run/log``, under
    a memory cap for a memory limit where one works, and ``taskset`` for the cores of the
    folder's ``cores`` file. ``watch.py`` ends it at its time limit. The memory cap is a cgroup of
    the attempt's own under ``memory_cgroup``, else ``systemd-run --user``. The environment's setup
    lines are trusted (ROADMAP §15) and run as given. The processes that the command leaves in
    the background are ended before ``exit_code`` is written, which frees the cores.
    """
    attempt = request_file.attempt
    folder = attempt.folder
    if not folder.is_absolute():
        msg = f"A run folder must be an absolute path: {folder}"
        raise ValueError(msg)
    limits = attempt.request.resources
    command = attempt.request.command
    limit = "-" if limits.time_limit_s is None else limits.time_limit_s
    caps = [
        # the environment's Python isn't the machine's, nor are its libraries: watch.py starts with
        # those found before the setup lines, and gives the command its own back. -I and -S: no
        # variable or package of the environment changes it
        'LD_LIBRARY_PATH="$chpc_libraries" LD_PRELOAD="$chpc_preload"',
        f'"$chpc_python" -I -S "$chpc_dir/{WATCH}" {limit} {KILL_AFTER_S} $$',
        '"${LD_LIBRARY_PATH+LD_LIBRARY_PATH=$LD_LIBRARY_PATH}"',
        '"${LD_PRELOAD+LD_PRELOAD=$LD_PRELOAD}"',
    ]
    memory: list[str] = []
    cleanup: list[str] = []
    if limits.memory_mb is not None:
        unit = f"chpc-{attempt.run_id}-{attempt.number}"
        if not _UNIT_NAME.fullmatch(unit):
            msg = f"A run ID must hold letters, digits, '_', '.' and '-' only: {attempt.run_id}"
            raise ValueError(msg)
        if memory_cgroup is not None:
            if not memory_cgroup.is_absolute():
                msg = f"A machine's memory cgroup must be an absolute path: {memory_cgroup}"
                raise ValueError(msg)
            # The cgroup goes once the command has ended. The kernel frees the processes of a
            # run killed for memory or canceled a moment after wait returns: rmdir fails until
            # then, so it is tried again, for a bounded time. A process that
            # chpc_end_left didn't end, such as one with its own session, keeps it.
            cleanup += [
                '  if [ -n "$chpc_cgroup" ]; then',
                "    chpc_n=0",
                '    until rmdir "$chpc_cgroup" 2>/dev/null || [ ! -d "$chpc_cgroup" ] \\',
                f'        || [ "$chpc_n" -ge {_CGROUP_TRIES} ]; do',
                "      chpc_n=$((chpc_n + 1)); sleep 0.1",
                "    done",
                "  fi",
            ]
            memory = _cgroup_lines(memory_cgroup / unit, limits.memory_mb)
        memory += _memory_lines(unit, limits.memory_mb, indent="  " if cleanup else "")
        if cleanup:
            memory.append("fi")
        # the cap's words, or none where no memory cap works
        caps.append('"$@"')
    # booked after run.sh was written: the booking writes the cores file
    caps.append('taskset -c "$(cat "$chpc_dir/cores")"')
    caps.append(shlex.join([command.program, *command.arguments]))
    bin_folder = shlex.quote(str(environment.path / "bin"))
    lines = [
        "#!/bin/sh",
        f"# composeui-hpc wrapper, format {FORMAT_VERSION}",
        "umask 077",
        f"chpc_dir={shlex.quote(str(folder))}",
        # Each file is written beside, then moved: a reader never sees it empty.
        (
            'chpc_put() { echo "$2" > "$chpc_dir/$1.tmp" && '
            'mv -f "$chpc_dir/$1.tmp" "$chpc_dir/$1"; }'
        ),
        *_END_LEFT.splitlines(),
        # command_ended comes before the wait for what the command left: when run.sh is killed
        # meanwhile, the cancel and a reader still find the command's own code. watch.py wrote it,
        # after canceled, unless the command never started, watch.py was killed, or the disk is
        # full.
        "chpc_finish() {",
        '  if [ ! -e "$chpc_dir/command_ended" ]; then',
        '    [ -z "$chpc_cancel" ] || chpc_put canceled 1',
        '    chpc_put command_ended "$1"',
        "  fi",
        f'  if [ -e "$chpc_dir/canceled" ] || [ "$1" -eq {EXIT_TIME_LIMIT} ] ||',
        '    [ -e "$chpc_dir/term_sending" ] || [ -e "$chpc_dir/term_sent" ]; then',
        f"    chpc_end_left {10 * KILL_AFTER_S}",
        "  else",
        "    chpc_end_left 50",
        "  fi",
        *cleanup,
        f'  chpc_put exit_code "$1"; chpc_put state {FolderState.ended.value}',
        "}",
        *_SETUP_ENDED.splitlines(),
        *SYNC.splitlines(),
        # sh runs no EXIT trap when a signal kills it: the signal is trapped, and the handler
        # marks the cancel, so that the command never starts after it, then passes TERM on to
        # watch.py, which decides. A handler decides nothing: in dash, a signal that comes as one
        # runs changes the result of its commands. Once the child is reaped, the handler never
        # signals its pid, which another process may have taken.
        "chpc_cancel=",
        "chpc_child=",
        "chpc_ended=",
        # Before pid, a signal is no cancel, which only marks the run: it comes from the machine,
        # such as at its shutdown. run.sh ends without a mark, and the run waits again.
        "chpc_on_signal() {",
        '  [ -n "$chpc_child" ] || [ -e "$chpc_dir/pid" ] || exit 1',
        '  touch "$chpc_dir/cancel_requested"',
        '  [ -z "$chpc_ended" ] || return 0',
        "  chpc_cancel=1",
        '  [ -z "$chpc_child" ] || chpc_end_child',
        "}",
        # python3 can be a script that starts Python as its child, and would end alone. Without
        # watch_pid, watch.py finds cancel_requested as it starts
        "chpc_end_child() {",
        '  chpc_watch=$(cat "$chpc_dir/watch_pid" 2>/dev/null) &&',
        '    kill -TERM "$chpc_watch" 2>/dev/null || kill -TERM "$chpc_child" 2>/dev/null',
        "}",
        "trap chpc_on_signal TERM INT HUP",
        *_WAIT,
        # pid is written under the run folder's lock, which a removal holds: the removal finds
        # pid, or run.sh finds the folder gone and starts nothing. Without command, a lock file
        # that can't be opened, in a folder gone, would end sh with its own code.
        (
            f'command exec 9>> "$chpc_dir/lock" && flock 9 && [ -e "$chpc_dir/request.json" ] '
            f"|| exit {EXIT_NO_RUN_FOLDER}"
        ),
        # boot_id first: a reader that finds pid finds the boot it belongs to. run.sh is the
        # session's leader, started by setsid: its pid is the session's. Without both, such as on
        # a full disk, the command would compute unseen, and another run could take its cores: it
        # never starts. A full disk refuses an exit_code too, but not a removal: without launched,
        # the run waits, and can be launched again. Nothing but exit follows, under the lock.
        (
            'chpc_put boot_id "$(cat /proc/sys/kernel/random/boot_id 2>/dev/null)" && '
            "chpc_put pid $$ || {"
        ),
        f"  {FREES_LAUNCHED}; exit 1; }}",
        # On the disk before the command starts: without its pid, after a power cut, the run would
        # start again.
        'chpc_sync "$chpc_dir/pid" "$chpc_dir"',
        # the locks are closed before the command: a run holds none while it runs. 8 is the
        # launch's, on launched (START_DIED)
        "exec 8>&- 9>&-",
        (
            f'cd "$chpc_dir/run" || {{ chpc_finish {EXIT_NO_RUN_FOLDER}; '
            f"exit {EXIT_NO_RUN_FOLDER}; }}"
        ),
        f'exec >> "$chpc_dir/run/{LOG}" 2>&1',
        f"chpc_put state {FolderState.running.value}",
        *_copy_lines(attempt),
        "",
        "chpc_python=$(command -v python3)",
        "chpc_libraries=${LD_LIBRARY_PATH-} chpc_preload=${LD_PRELOAD-}",
        # a flag, not a trap taken back after them: the setup lines can have set their own
        "chpc_setup=1",
        "trap 'chpc_setup_ended \"$?\"' EXIT",
        "# the environment's setup lines, as given (trusted)",
        *environment.setup,
        # what they set for themselves would change the lines below: a set -e ends run.sh at a
        # command that fails, before its exit_code, and an IFS makes one word of several pids
        "set +eu; unset IFS; chpc_setup=",
        # the setup lines can have set their own, or none
        "trap chpc_on_signal TERM INT HUP",
        "",
        (
            f"export OMP_NUM_THREADS={limits.threads} TMPDIR={shlex.quote(str(tmpdir))} "
            f'PATH={bin_folder}:"$PATH"'
        ),
        # The MPI libraries' own binding would move the ranks off the run's cores. Open MPI 5
        # binds in its launcher, PRRTE, which reads only its own variable.
        "export OMPI_MCA_hwloc_base_binding_policy=none HYDRA_BIND=none",
        "export PRTE_MCA_hwloc_default_binding_policy=none",
        "",
        *memory,
        # A cancel that found no pid could only leave cancel_requested: it is read here.
        'if [ -n "$chpc_cancel" ] || [ -e "$chpc_dir/cancel_requested" ]; then',
        (
            f"  chpc_cancel=1; chpc_finish {EXIT_CANCELED_BEFORE_START}; "
            f"exit {EXIT_CANCELED_BEFORE_START}"
        ),
        "fi",
        # In the background, so that the trap runs meanwhile. A cancel that came before the child
        # has a pid is passed on here: watch.py may have looked for cancel_requested before.
        " \\\n  ".join(caps) + " </dev/null &",
        "chpc_child=$!",
        '[ -z "$chpc_cancel" ] || chpc_end_child',
        "chpc_wait",
        "chpc_ended=1",
        # without the file, watch.py was killed, or the disk is full: its own code says the most
        '! chpc_n=$(cat "$chpc_dir/command_ended" 2>/dev/null) || chpc_code=$chpc_n',
        'chpc_finish "$chpc_code"',
    ]
    return "\n".join(lines) + "\n"


SLURM_MARGIN_S = 300
"""What SLURM's time limit adds to the run's: the setup, the copies and the save of the results.

``watch.py`` ends the command at the run's own limit first, with one ``TERM``.
"""

EXIT_CLAIMED = 75
"""The exit code of a SLURM job that finds that its run isn't its own to run.

It writes nothing in the run folder: SLURM alone shows this code.
"""

# chpc_claims: whether this job is the one that runs the command (ROADMAP §9). The file claim gets
# its name by a hard link, which one process only can make, also when the file system shows it late.
# A file system without hard links gets it by noclobber. The same job started again by SLURM finds
# its first claim, and doesn't start the command again.
_CLAIM = r"""chpc_claims() {
  # without SLURM, such as started by the provider of a plain machine: on the login node
  [ -n "${SLURM_JOB_ID:-}" ] || return 1
  [ -e "$chpc_dir/request.json" ] && [ ! -e "$chpc_dir/claim" ] || return 1
  chpc_mine="job $SLURM_JOB_ID $(uname -n) $$"
  chpc_new=$chpc_dir/claim.$(uname -n).$$
  echo "$chpc_mine" > "$chpc_new" || return 1
  ln "$chpc_new" "$chpc_dir/claim" 2>/dev/null || [ -e "$chpc_dir/claim" ] ||
    (set -C; echo "$chpc_mine" > "$chpc_dir/claim") 2>/dev/null
  rm -f "$chpc_new"
  [ "$(cat "$chpc_dir/claim" 2>/dev/null)" = "$chpc_mine" ]
}
"""


def slurm_job_name(folder: PurePosixPath) -> str:
    """Return the name of the SLURM job of the run in ``folder``: the job is found by it."""
    return f"chpc-{folder.name}"


def slurm_script(
    request_file: RequestFile, environment: Environment, tmpdir: PurePosixPath, cluster: Slurm
) -> str:
    """Return the text of the ``run.sh`` that ``sbatch`` submits to ``cluster``.

    SLURM gives the job its cores and its memory, and ends what the command leaves. ``watch.py``
    ends the command at its time limit, before SLURM's own, and writes ``exit_code``: ``run.sh``
    writes it only when ``watch.py`` can't. A cancel sends ``USR1``. SLURM sends ``TERM``, to the
    command too.
    """
    attempt = request_file.attempt
    folder = attempt.folder
    if not folder.is_absolute():
        msg = f"A run folder must be an absolute path: {folder}"
        raise ValueError(msg)
    limits = attempt.request.resources
    command = attempt.request.command
    limit = "-" if limits.time_limit_s is None else limits.time_limit_s
    watch = [
        # as in run_script. The session is what watch.py ends once the command has ended
        'LD_LIBRARY_PATH="$chpc_libraries" LD_PRELOAD="$chpc_preload"',
        f'setsid "$chpc_python" -I -S "$chpc_dir/{WATCH}" {limit} {KILL_AFTER_S} {SLURM}',
        '"${LD_LIBRARY_PATH+LD_LIBRARY_PATH=$LD_LIBRARY_PATH}"',
        '"${LD_PRELOAD+LD_PRELOAD=$LD_PRELOAD}"',
        shlex.join([command.program, *command.arguments]),
    ]
    bin_folder = shlex.quote(str(environment.path / "bin"))
    lines = [
        "#!/bin/sh",
        f"# composeui-hpc wrapper for SLURM, format {FORMAT_VERSION}",
        *(f"#SBATCH {option}" for option in _slurm_options(attempt, cluster)),
        "umask 077",
        f"chpc_dir={shlex.quote(str(folder))}",
        (
            'chpc_put() { echo "$2" > "$chpc_dir/$1.tmp" && '
            'mv -f "$chpc_dir/$1.tmp" "$chpc_dir/$1"; }'
        ),
        # chpc_cancel says that the command must not start, or was told to end, and chpc_cause by
        # whom: a cancel, or SLURM. A cancel read in cancel_requested has no signal
        "chpc_finish() {",
        '  [ -z "$chpc_cancel" ] || chpc_cause=${chpc_cause:-cancel}',
        f'  chpc_put exit_code "$1 ${{chpc_cause:--}}"; chpc_put state {FolderState.ended.value}',
        "}",
        *_SETUP_ENDED.splitlines(),
        *_CLAIM.splitlines(),
        "chpc_cancel=; chpc_cause=; chpc_child=; chpc_watching=; chpc_ended=",
        "chpc_on_cancel() {",
        '  [ -z "$chpc_ended" ] || return 0',
        "  chpc_cancel=1; chpc_cause=${chpc_cause:-cancel}",
        '  [ -z "$chpc_child" ] || chpc_end_child',
        "}",
        "chpc_on_slurm() {",
        '  [ -z "$chpc_ended" ] || return 0',
        f"  chpc_cancel=1; chpc_cause=${{chpc_cause:-{SLURM}}}",
        "}",
        # a copy of the inputs has no watch.py
        "chpc_end_child() {",
        '  if [ -n "$chpc_watching" ]; then',
        '    chpc_watch=$(cat "$chpc_dir/watch_pid" 2>/dev/null) &&',
        '      kill -USR1 "$chpc_watch" 2>/dev/null || kill -USR1 "$chpc_child" 2>/dev/null',
        '  else kill -TERM "$chpc_child" 2>/dev/null; fi',
        "}",
        # before the claim: a cancel that finds the claim sends USR1
        *_SLURM_TRAPS,
        *_WAIT,
        "if ! chpc_claims; then",
        '  echo "The run was canceled, removed or started already: this job doesn\'t start it."',
        f"  exit {EXIT_CLAIMED}",
        "fi",
        f"chpc_put state {FolderState.running.value}",
        (
            f'cd "$chpc_dir/run" || {{ chpc_finish {EXIT_NO_RUN_FOLDER}; '
            f"exit {EXIT_NO_RUN_FOLDER}; }}"
        ),
        f'exec >> "$chpc_dir/run/{LOG}" 2>&1',
        *_copy_lines(attempt),
        "",
        "chpc_python=$(command -v python3) || chpc_python=python3",
        "chpc_libraries=${LD_LIBRARY_PATH-} chpc_preload=${LD_PRELOAD-}",
        "chpc_setup=1",
        "trap 'chpc_setup_ended \"$?\"' EXIT",
        "# the environment's setup lines, as given (trusted)",
        *environment.setup,
        "set +eu; unset IFS; chpc_setup=",
        *_SLURM_TRAPS,
        "",
        (
            f"export OMP_NUM_THREADS={limits.threads} TMPDIR={shlex.quote(str(tmpdir))} "
            f'PATH={bin_folder}:"$PATH"'
        ),
        "",
        'if [ -n "$chpc_cancel" ] || [ -e "$chpc_dir/cancel_requested" ]; then',
        (
            f"  chpc_cancel=1; chpc_finish {EXIT_CANCELED_BEFORE_START}; "
            f"exit {EXIT_CANCELED_BEFORE_START}"
        ),
        "fi",
        # the node has its own temporary folder, which Test connection can't make
        'mkdir -p "$TMPDIR"',
        # in the background, so that the traps run meanwhile
        " \\\n  ".join(watch) + " </dev/null &",
        "chpc_child=$! chpc_watching=1",
        # a cancel that came before the child has a pid is passed on here
        '[ "$chpc_cause" != cancel ] || chpc_end_child',
        "chpc_wait",
        "chpc_ended=1",
        'if [ ! -e "$chpc_dir/exit_code" ]; then',
        # watch.py was killed, such as for the memory: the command ends before exit_code says so
        '  pkill -KILL -s "$chpc_child" 2>/dev/null',
        # it can have noted the command's own end before
        '  if chpc_noted=$(cat "$chpc_dir/command_ended" 2>/dev/null); then',
        f'    chpc_put exit_code "$chpc_noted"; chpc_put state {FolderState.ended.value}',
        '  else chpc_finish "$chpc_code"; fi',
        "fi",
        'exit "$chpc_code"',
    ]
    return "\n".join(lines) + "\n"


_SLURM_TRAPS = ("trap chpc_on_cancel USR1", "trap chpc_on_slurm TERM INT HUP")


def _slurm_options(attempt: Attempt, cluster: Slurm) -> list[str]:
    """Return the options of ``sbatch`` for the attempt, the machine's first: the last one wins."""
    limits = attempt.request.resources
    options = [
        *cluster_options(cluster),
        f"--job-name={slurm_job_name(attempt.folder)}",
        # in the run folder, where sbatch runs: a path here would need its own quoting
        "--output=slurm.log",
        "--open-mode=append",
        "--no-requeue",
    ]
    options += [f"--ntasks={max(limits.ranks, 1)}", f"--cpus-per-task={limits.threads}"]
    if limits.memory_mb is not None:
        options.append(f"--mem={limits.memory_mb}M")
    if limits.time_limit_s is not None:
        minutes = math.ceil((limits.time_limit_s + SLURM_MARGIN_S) / 60)
        options.append(f"--time={minutes}")
    return options


def _cgroup_lines(cgroup: PurePosixPath, memory_mb: int) -> list[str]:
    """Return the lines of ``run.sh`` that cap the run in ``cgroup``, opened by an ``if``.

    ``run.sh`` makes the cgroup, writes its limits, and moves a first process into it: the
    move needs the session in the machine's memory cgroup too. A folder without
    ``cgroup.procs`` isn't a cgroup, such as a workspace given by mistake: nothing is made
    there. Where it all works, the positional parameters hold a ``sh`` that moves itself into
    the cgroup, then runs the rest of the command line. Otherwise, the ``else`` that follows
    tries ``systemd-run --user``.
    """
    return [
        "# the memory cap, in a cgroup of the run's own under the machine's memory cgroup",
        f"chpc_cgroup={shlex.quote(str(cgroup))}",
        f"if {{ [ -e {shlex.quote(str(cgroup.parent / 'cgroup.procs'))} ] \\",
        '    && mkdir "$chpc_cgroup" \\',
        f'    && echo {memory_mb}M > "$chpc_cgroup/memory.max" \\',
        # as MemorySwapMax=0; and the whole run ends on its limit, not one of its processes
        '    && echo 0 > "$chpc_cgroup/memory.swap.max" \\',
        '    && echo 1 > "$chpc_cgroup/memory.oom.group" \\',
        '    && sh -c \'echo $$ > "$1/cgroup.procs"\' sh "$chpc_cgroup"; } 2>/dev/null; then',
        '  set -- sh -c \'echo $$ > "$0/cgroup.procs" && exec "$@"\' "$chpc_cgroup"',
        # the removal of the run folder removes a cgroup that run.sh couldn't, if it was killed
        '  chpc_put cgroup "$chpc_cgroup"',
        f"  chpc_put memory_cap {MemoryCap.cgroup.value}",
        "else",
        '  rmdir "$chpc_cgroup" 2>/dev/null',
        "  chpc_cgroup=",
        "  echo \"The machine's memory cgroup doesn't work: systemd-run --user is tried.\"",
    ]


def _memory_lines(unit: str, memory_mb: int, *, indent: str = "") -> list[str]:
    """Return the lines of ``run.sh`` that choose how to cap the run's memory, and record it.

    ``systemd-run --user`` is tried first, bounded, with the run's properties: on a machine
    without a user session of systemd, or one that refuses a property or sets no limit, the run
    goes on without a cap, rather than fail (ROADMAP §9). The positional parameters then hold the
    cap's words, or nothing: ``"$@"`` gives them to the command line without a split of a word.
    The ``memory_cap`` file records the choice.
    """
    # From version 258, systemd-run replaces the $ of the command's own arguments, such as ${x},
    # unless it is told not to; before version 254, it refuses the option that tells it so.
    # Without MemorySwapMax=0, a run past MemoryMax goes on in the swap, and is never killed:
    # the cap would only slow it down.
    properties = f"-p MemoryMax={memory_mb}M -p MemorySwapMax=0"
    lines = [
        "# the memory cap, where systemd-run --user sets it: the run goes on without it elsewhere",
        f"case $(timeout {_MEMORY_PROBE_S} systemd-run --help 2>/dev/null) in",
        "  *--expand-environment*) chpc_literal=--expand-environment=no ;;",
        "  *) chpc_literal= ;;",
        "esac",
        f"if timeout {_MEMORY_PROBE_S} systemd-run --user --scope --quiet {properties} \\",
        f"    $chpc_literal -- sh -c {shlex.quote(MEMORY_PROBE)} >/dev/null 2>&1; then",
        f"  set -- systemd-run --user --scope --quiet --unit={unit} \\",
        f"    {properties} $chpc_literal --",
        f"  chpc_put memory_cap {MemoryCap.systemd.value}",
        "else",
        "  set --",
        "  echo \"The memory isn't capped: systemd-run --user can't cap it on this machine.\"",
        f"  chpc_put memory_cap {MemoryCap.uncapped.value}",
        "fi",
    ]
    return [indent + line for line in lines]


def _copy_lines(attempt: Attempt) -> list[str]:
    """Return the lines of ``run.sh`` that copy the inputs from earlier runs, each once.

    Each copy runs in the background, as the command does, so that a cancel ends it: the run is
    then canceled, and the command never starts. A copy that fails ends the run with
    ``EXIT_EARLIER_INPUT``, its reason in the log. The cores are booked during the copies; the
    time limit doesn't count them.
    """
    earlier = tuple(dict.fromkeys(attempt.request.earlier_inputs))
    if not earlier:
        return []
    lines = [
        "",
        "# the inputs from earlier runs, copied: the new run never changes an earlier run's files",
        *EARLIER_CHECK.splitlines(),
        # a cancel that found no pid leaves only cancel_requested: it is read before each copy
        "chpc_asked() {",
        '  [ -n "$chpc_cancel" ] || [ ! -e "$chpc_dir/cancel_requested" ] || chpc_cancel=1',
        '  [ -n "$chpc_cancel" ]',
        "}",
        "chpc_copy() {",
        "  chpc_asked && return 0",
        '  chpc_earlier "$1" "$2" && mkdir -p -- "${3%/*}" || return 1',
        "  chpc_asked && return 0",
        '  cp -R -P --reflink=auto -- "$1/run/$2" "$3" &',
        "  chpc_child=$!",
        '  [ -z "$chpc_cancel" ] || kill -TERM "$chpc_child" 2>/dev/null',
        "  chpc_wait",
        "  chpc_child=",
        '  [ "$chpc_code" -eq 0 ] || return "$chpc_code"',
        # A removal moves the folder first: still there, nothing went during the copy. cp alone
        # can't tell: a folder emptied just before cp lists it is copied empty, without an error.
        '  [ -d "$1" ] || {',
        '    echo "The earlier run $chpc_n was removed during the copy." >&2; return 1; }',
        "}",
        "chpc_copied() {",
        (
            f"  chpc_asked && {{ chpc_finish {EXIT_CANCELED_BEFORE_START}; "
            f"exit {EXIT_CANCELED_BEFORE_START}; }}"
        ),
        '  [ "$1" -eq 0 ] && return',
        '  echo "An input from an earlier run couldn\'t be copied."',
        f"  chpc_finish {EXIT_EARLIER_INPUT}; exit {EXIT_EARLIER_INPUT}",
        "}",
    ]
    for one in earlier:
        destination = earlier_path(attempt, one)
        lines.append(
            f"chpc_copy {shlex.join([str(one.folder), str(one.path), str(destination)])}; "
            "chpc_copied $?"
        )
    return lines


def app_files(files: Mapping[str, bytes]) -> dict[PurePosixPath, bytes]:
    """Return the app's files of a run by their path in its working folder ``run/``.

    Raise ``ValueError`` for a path that would leave ``run/`` or overwrite the run's log: an
    empty or absolute path, one with ``..``, a backslash or a NUL, ``log`` or a path under it,
    two names of one path, or a file that is the folder of another.
    """
    checked: dict[PurePosixPath, bytes] = {}
    for name, data in files.items():
        path = PurePosixPath(name)
        if (
            not path.parts
            or path.is_absolute()
            or ".." in path.parts
            or "\\" in name
            or "\0" in name
            or path.parts[0] == LOG.name
        ):
            msg = (
                f"An app's file must be a path in the run's working folder, other than its log "
                f"{LOG}: {name!r}"
            )
            raise ValueError(msg)
        if path in checked:
            msg = f"Two of the app's files have the path {path}."
            raise ValueError(msg)
        checked[path] = data
    for path in checked:
        folder = next((parent for parent in path.parents if parent in checked), None)
        if folder is not None:
            msg = f"The app's file {folder} is also the folder of {path}."
            raise ValueError(msg)
    return checked


NEVER_SENT = ".never-sent-"
"""The start of the name of an empty file beside the run folders: an attempt never to send again.

A removal leaves it for an attempt canceled or removed before its start, and for one that was taken
over. The computer that sends it may not know yet, such as one that sleeps between two tries of
its send: it would compute the run again. On a full disk, it is the folder's ``run.sh`` instead.
"""

NEVER_SENT_DAYS = 30
"""The days that a ``NEVER_SENT`` file stays: a later removal that leaves one removes the older.

Much longer than a send can last before it makes its folder: see ``SEND_LIMIT``.
"""

SEND_LIMIT = timedelta(days=1)
"""How long after its start a send can still make its run folder, such as on a computer that slept.

``RunJobs`` doesn't try a send again after it either. The wall clock measures it:
``time.monotonic`` stops while the computer sleeps.
"""

# mkdir without -p fails when the folder exists: two runs with the same ID never share it.
# NEVER_SENT is read once the folder is made: a removal leaves it before it frees the name, or
# just after on a full disk without hard links.
# Two attempts of a run never go on together: the one before has ended, or never starts, and none
# comes after. The other attempts are read last, once this one has its request.json: of two made
# at once, by two computers, one at least finds the other. A folder without request.json is what
# a cut send left, or is being made: its maker then finds this one. $1: the run folder; $2: the
# first attempt's; $3: this attempt's number.
_CREATE = (
    ALIVE
    + f"""umask 077
d=$1
chpc_refuse() {{ rm -rf -- "$d"; echo "$1" >&2; exit {_EXIT_REFUSED}; }}
{_SLURM_OVER}chpc_over() {{
  [ ! -e "$1/exit_code" ] || return 0
  if [ -e "$1/slurm" ]; then chpc_slurm_over "$1"; return; fi
  if pid=$(cat "$1/pid" 2>/dev/null); then
    case $pid in ''|0|*[!0-9]*) return 0; esac
    boot=$(cat /proc/sys/kernel/random/boot_id 2>/dev/null)
    [ "$(cat "$1/boot_id" 2>/dev/null)" != "$boot" ] || ! chpc_alive "$1" "$pid"
  else
    [ -e "$1/cancel_requested" ]
  fi
}}
if ! mkdir -- "$d"; then
  [ -e "$d" ] && exit {_EXIT_EXISTS}
  exit 1
fi
[ ! -e "$(dirname -- "$d")/{NEVER_SENT}$(basename -- "$d")" ] ||
  chpc_refuse "The run was canceled or removed: it isn't sent again."
mkdir -- "$d/run" && tar -x -f - -C "$d" || {{ rm -rf -- "$d"; exit 1; }}
for other in "$2" "$2".*; do
  [ "$other" != "$d" ] && [ -e "$other/request.json" ] || continue
  if [ "$other" = "$2" ]; then n=1; else n=${{other##*.}}; fi
  case $n in ''|*[!0-9]*) continue; esac
  [ "$n" -lt "$3" ] ||
    chpc_refuse "The attempt $n of the run is on the machine already: this one is out of date."
  chpc_over "$other" ||
    chpc_refuse "The attempt $n of the run goes on: take it over to follow it."
done
"""
)


def create_run_folder(  # noqa: PLR0913 (each setting is a keyword argument)
    transport: Transport,
    request_file: RequestFile,
    script: str,
    *,
    timeout: float,
    files: Optional[Mapping[PurePosixPath, bytes]] = None,
    slurm: bool = False,
    send_id: Optional[str] = None,
) -> None:
    """Make the attempt's run folder, with ``request.json``, ``run.sh`` and ``watch.py``.

    The folder has ``run/`` and ``holder`` too, its ``lock``, empty, which a takeover and a removal
    take, and a blank ``cannot_start``, which a launch that fails fills. ``files`` are the app's
    files, by their path in ``run/``, as ``app_files`` checks them. The computer that starts
    the run holds it. The folder is readable by the account only. Raise ``RunFolderExistsError``
    when the folder exists, and ``RunFolderError`` when it can't be made; a folder half made is
    removed. ``RunFolderError`` too for an attempt that a removal left never to send, while an
    earlier attempt of the run goes on, and when a later one is on the machine. ``slurm`` writes
    the name of the run's SLURM job too, by which it is found. ``send_id`` tells this folder from
    the one that another try of the send made under the same name: a file of this name holds it.
    """
    attempt = request_file.attempt
    folder = attempt.folder
    if not folder.is_absolute():
        msg = f"A run folder must be an absolute path: {folder}"
        raise ValueError(msg)
    members = {(WORKING_FOLDER / name).as_posix(): data for name, data in (files or {}).items()}
    members.update(
        {
            # before request.json: a takeover that has read it must not lock a file that tar
            # then replaces. With it, the removal of a send that filled the disk needs no new file
            "lock": b"",
            # before request.json: a run folder with a request.json has its holder
            "holder": f"{request_file.computer}\n".encode(),
            CANNOT_START: b" " * CANNOT_START_SIZE,
            "request.json": (
                to_versioned_json(request_file, request_format(request_file, slurm=slurm)) + "\n"
            ).encode(),
            WATCH: _WATCH_SCRIPT,
            "run.sh": script.encode(),
        }
    )
    if slurm:
        members["slurm"] = f"{slurm_job_name(folder)}\n".encode()
    if send_id is not None:
        members["send_id"] = send_id.encode()
    completed = transport.run(
        [
            *("sh", "-c", _CREATE, "sh", str(folder)),
            *(str(folder.with_name(attempt_name(attempt.run_id, 1))), str(attempt.number)),
        ],
        timeout=timeout,
        stdin=_tar(members),
    )
    if completed.returncode == _EXIT_EXISTS:
        msg = f"The run folder exists already: {folder}"
        raise RunFolderExistsError(msg)
    error = completed.stderr.decode(errors="replace").strip()
    if completed.returncode == _EXIT_REFUSED:
        raise AttemptRefusedError(error)
    if completed.returncode != 0:
        msg = f"The run folder {folder} couldn't be made: {error}"
        raise RunFolderError(msg)


def _tar(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, data in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            member.mode = 0o600
            member.mtime = int(time.time())  # tar warns on a time stamp of 1970
            archive.addfile(member, io.BytesIO(data))
    return buffer.getvalue()
