"""The provider of a plain machine: ``run.sh`` started detached, read from its run folder.

For ``local`` and ``ssh`` machines: nothing is installed on the machine. The run folder is the
authority on a run (ROADMAP §10): ``run.sh`` writes its ``boot_id``, ``pid``, ``state``,
``canceled``, ``out_of_memory``, ``command_ended`` and ``exit_code``, and the provider reads them
back.
"""

from __future__ import annotations

import abc
import contextlib
import logging
import math
import os
import platform
import re
import shlex
import sys
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Callable, ClassVar, Optional, Union

import attrs
from typing_extensions import override

from composeui_hpc.runner.bookings import (
    EXIT_NOT_STARTED,
    CoreCount,
    NoFreeCores,
    NotStartedError,
    book_cores,
    cores_wanted,
    count_cores,
)
from composeui_hpc.runner.cores import CoreListError, parse_cores
from composeui_hpc.runner.inputs import (
    KEPT_INPUTS,
    KeptInputs,
    KeptInputsError,
    KeptStudy,
    read_studies,
    study_text,
)
from composeui_hpc.runner.model import (
    ALL_CORES,
    Attempt,
    ExecutionState,
    Local,
    Resources,
    RunRef,
    RunState,
)
from composeui_hpc.runner.providers.base import (
    LOG_GONE,
    SIZES_TIMEOUT_S,
    EarlierRunGoneError,
    FolderSize,
    KeptRunError,
    ObservedRun,
    ProviderError,
    RemoteCopyGoneError,
    RequestRefusedError,
    RunBusyError,
    RunResults,
    RunTakenOverError,
    StoredRun,
    StoredRuns,
    StoredSizes,
    UnreadableFolder,
    WaitingForCoresError,
)
from composeui_hpc.runner.providers.shared import (
    EXIT_KILLED,
    FORMATS,
    GONE_REASON,
    FolderFiles,
    check_cores,
    check_request,
    environment_of,
    first_attempt,
    folder_state,
    following_attempt,
    held_by_other_app,
    machine_cores,
    read_cores,
    read_holder,
    read_memory_cap,
    read_request,
    read_retrievals,
    wait_for_end,
)
from composeui_hpc.runner.runfolder import (
    ALIVE,
    EARLIER_CHECK,
    EARLIER_GONE,
    FORMAT_CHOICE,
    FREES_LAUNCHED,
    KILL_AFTER_S,
    NEVER_SENT,
    NEVER_SENT_DAYS,
    REQUEST_FORMAT,
    SEND_LIMIT,
    START_DIED,
    SYNC,
    AttemptRefusedError,
    FolderState,
    RequestFile,
    Retrieval,
    RunFolderError,
    RunFolderExistsError,
    app_files,
    create_run_folder,
    run_script,
)
from composeui_hpc.runner.serialization import (
    FORMAT_VERSION,
    NewerFormatError,
    UnreadableError,
    from_versioned_json,
    to_json,
)
from composeui_hpc.runner.transfers import (
    RESULTS,
    FileList,
    NotEnoughSpaceError,
    PartlyRetrievedError,
    check_free_space,
    parse_listing,
    sync_files,
)
from composeui_hpc.runner.transfers import retrieve as retrieve_files
from composeui_hpc.runner.transport.errors import TransferError, TransportError, decode_output
from composeui_hpc.runner.watch_remote import TERM_SENDING, TERM_SENT

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence
    from pathlib import Path

    from composeui_hpc.runner.model import Machine, RunRequest
    from composeui_hpc.runner.transfers import RemoteFile
    from composeui_hpc.runner.transport import Completed, Transport

_LOGGER = logging.getLogger(__name__)

OTHER_KIND = "The run was started by SLURM: change the machine's kind back to act on it."

CANCEL_GRACE_S = 30
"""The grace between ``TERM`` to a canceled run and ``KILL`` to what is left of it."""

_BYTES_PER_KB = 1024
_BYTES_PER_GB = 1024**3
_TENTHS = 10  # the scripts below wait in steps of 0.1 s
_AFTER_KILL_S = 10  # how long KILL may take to empty the session
# how long a run.sh in doubt can wait before its TERM, and a little more
_DOUBT_OF_RUN_SH_S = KILL_AFTER_S + 5

# The cores that the account's processes may use, as the booking counts them: nproc alone would
# give OMP_NUM_THREADS instead.
_NPROC = ("env", "-u", "OMP_NUM_THREADS", "-u", "OMP_THREAD_LIMIT", "nproc")

# The workspace, made if missing, for the account only; then the cores that the account's
# processes may use, as the booking reads them: sched_getaffinity, which leaves out the offline
# cores that /proc/self/status lists. taskset's text is translated: some languages have no ": "
# before the list. $1: the workspace.
_WORKSPACE = """umask 077
mkdir -p -- "$1" && LC_ALL=C taskset -cp "$$" | sed 's/.*: //'
"""

# Whether the inputs from earlier runs can be copied, then the kB that they take. A path that
# can't be copied ends the command with chpc_earlier's code, its earlier folder on standard
# output and the reason on standard error. $@: each earlier folder, then its path.
_EARLIER_SIZE = (
    EARLIER_CHECK
    + """k=0
while [ "$#" -gt 1 ]; do
  chpc_earlier "$1" "$2" || { c=$?; printf '%s' "$1"; exit "$c"; }
  s=$(du -sk -- "$1/run/$2") || exit 1
  k=$((k + ${s%%[!0-9]*})); shift 2
done
echo "$k"
"""
)

# The inputs are in the run folder: it waits for its cores. $1: the run folder.
_SENT = f"""umask 077
echo {FolderState.sent.value} > "$1/state.tmp" && mv -f "$1/state.tmp" "$1/state"
"""

# Start run.sh in a session of its own, so that it outlives the connection and the app, then wait
# until it has written its pid: from then on, it has trapped TERM and a cancel reaches it. launched
# is made only if it doesn't exist: of two launches, one at most starts run.sh, which would
# otherwise run the command twice. It gets its name with a hard link, once it holds the machine's
# name: a launch killed before run.sh starts leaves none, or one that nobody locks (START_DIED). A
# file system without hard links gets it by noclobber, filled just after. The other name is this
# launch's own: another machine that shares the folder makes its own. launched is locked by its own
# name: some file systems don't show a lock from one hard link to the other. A launch that stops
# waiting keeps it, as run.sh may still start. It is removed once run.sh can't start the command
# any more, and the run waits to be launched again: by run.sh when it can't write its pid, and here
# when run.sh has ended without one, such as without setsid. The next booking removes it for a
# run.sh that died since (START_DIED). setsid doesn't fork here, so its process is run.sh's.
# Whether it goes on is read before the pid: a run.sh that ended since wrote its pid before, or
# never will. The cores file goes too: the booking then no longer holds the cores (is_stale), also
# on a full disk, which refuses a write. A run.sh of version 0.1.0, without FREES_LAUNCHED, can
# have run the command without a pid: launched stays, so that the command never runs twice. run.sh
# inherits the lock, on the file descriptor 8: START_DIED then sees a run.sh that died later. A
# reader can hold the lock for a moment: flock waits. chpc_sync keeps the text through a power cut.
# chpc_refuse reads launched again: version 0.1.0 can have made it meanwhile, and its run.sh reads
# cores. This runs under the bookings' lock, just after the booking: another booking finds the pid,
# or waits. 9>&- closes this lock in run.sh, which outlives the launch. $1: the run folder; $2: the
# wait for the pid, in tenths of a second.
_LAUNCH = (
    SYNC
    + f"""umask 077
d=$1; host=$(uname -n); new="$d/launched.$host.$$"
gone="The run folder no longer exists: the run was removed as it started."
chpc_refuse() {{
  chpc_started; rm -f "$new" "$d/cores"
  if [ -d "$d" ]; then why="$1: is the disk full?"; else why=$gone; fi
  echo "$why" >&2; exit {EXIT_NOT_STARTED}
}}
chpc_started() {{
  [ -e "$d/launched" ] || return 0
  rm -f "$new"; echo "The run has started already." >&2; exit {EXIT_NOT_STARTED}
}}
chpc_fill() {{ (echo "$host" > "$1") 2>/dev/null && {{ chpc_sync "$1" || :; }}; }}
no_file="The run folder takes no new file"
if [ -e "$d/slurm" ]; then
  rm -f "$d/cores"; echo "{OTHER_KIND}" >&2; exit {EXIT_NOT_STARTED}
fi
chpc_started
rm -f "$d/launched.$host."*
chpc_fill "$new" || chpc_refuse "$no_file"
if ! ln "$new" "$d/launched" 2>/dev/null; then
  (set -C; : > "$d/launched") 2>/dev/null || chpc_refuse "$no_file"
  chpc_fill "$d/launched" || {{ rm -f "$d/launched"; chpc_refuse "$no_file"; }}
fi
rm -f "$new"
command exec 8>> "$d/launched" && flock -w 5 8 || {{
  rm -f "$d/launched"
  chpc_refuse "The launch couldn't lock the run folder's launched file"
}}
setsid nohup sh "$d/run.sh" </dev/null >/dev/null 2>&1 9>&- &
child=$!; i=0
while [ ! -e "$d/pid" ]; do
  goes_on=1; kill -0 "$child" 2>/dev/null || goes_on=
  if [ -z "$goes_on" ] || [ ! -e "$d/launched" ]; then
    [ -e "$d/pid" ] && break
    if [ ! -d "$d" ]; then
      why=$gone
    elif [ -e "$d/launched" ]; then
      why="run.sh ended without its pid: are setsid and nohup installed?"
    else
      why="run.sh couldn't write its pid: is the disk full?"
    fi
    grep -qsF {shlex.quote(FREES_LAUNCHED)} "$d/run.sh" && rm -f "$d/launched" "$d/cores"
    echo "$why" >&2; exit {EXIT_NOT_STARTED}
  fi
  [ "$i" -lt "$2" ] ||
    {{ echo "run.sh hasn't started yet: it still may." >&2; exit {EXIT_NOT_STARTED}; }}
  sleep 0.1; i=$((i + 1))
done
"""
)

# One line per run folder, in the order of the arguments, with its index first:
#   <index> folder <state or -, or slurm for a run of a SLURM cluster> <exit_code or ->
#     <cancel_requested 0/1> <canceled 0/1>
#     <out_of_memory 0/1> <time_limit_reached 0/1> <pid 0/1> <alive 0/1> <launched 0/1>
#     <cores or -> <memory_cap or -> <holder, empty when missing>
#     <taken_over, the same> <why the last launch failed, or blanks>
#   <index> missing
# "alive" is read before exit_code: run.sh writes exit_code before it ends, so a process
# found gone has either written exit_code by then, or never will. command_ended then has the
# command's code, when run.sh was killed as it ended what the command left. cores is read after
# launched: until the launch, the run can be booked again, on other cores. A run whose start died
# counts as not launched: the next booking removes its launched. Tabs and newlines in a file
# become spaces: a line never spills into the next. The blanks after the reason become one: each
# check would read 1 KB more per run.
_STATES = (
    ALIVE
    + START_DIED
    + r"""boot=$(cat /proc/sys/kernel/random/boot_id 2>/dev/null)
i=0
for d do
  if [ -d "$d" ]; then
    started=0; alive=0
    if pid=$(cat "$d/pid" 2>/dev/null); then
      started=1
      case $pid in ''|0|*[!0-9]*) ;; *)
        [ "$(cat "$d/boot_id" 2>/dev/null)" = "$boot" ] && chpc_alive "$d" "$pid" && alive=1
      esac
    fi
    code=$(tr '\t\n' '  ' 2>/dev/null < "$d/exit_code") || code=-
    if [ "$code" = - ] && [ "$alive" = 0 ]; then
      code=$(tr '\t\n' '  ' 2>/dev/null < "$d/command_ended") || code=-
    fi
    state=$(tr '\t\n' '  ' 2>/dev/null < "$d/state") || state=-
    [ ! -e "$d/slurm" ] || { state=slurm; code=-; }
    asked=0; [ -e "$d/cancel_requested" ] && asked=1
    canceled=0; [ -e "$d/canceled" ] && canceled=1
    oom=0; [ -e "$d/out_of_memory" ] && oom=1
    # version 0.1.0, whose folders hold no watch.py, left the code 124 alone to say it
    limited=1; [ -e "$d/watch.py" ] && [ ! -e "$d/time_limit_reached" ] && limited=0
    launched=0; [ -e "$d/launched" ] && ! chpc_start_died "$d" && launched=1
    cores=$(tr '\t\n' '  ' 2>/dev/null < "$d/cores") || cores=-
    memory=$(tr '\t\n' '  ' 2>/dev/null < "$d/memory_cap") || memory=-
    why=$(tr -s '\t\n ' '   ' 2>/dev/null < "$d/cannot_start")
    holder=$(tr '\t\n' '  ' 2>/dev/null < "$d/holder")
    taker=$(tr '\t\n' '  ' 2>/dev/null < "$d/taken_over")
    printf '%s\tfolder\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$i" "$state" \
      "$code" "$asked" "$canceled" "$oom" "$limited" "$started" "$alive" "$launched" "$cores" \
      "$memory" "$holder" "$taker" "$why"
  else
    printf '%s\tmissing\n' "$i"
  fi
  i=$((i + 1))
done
"""
)

# The exit codes of the commands below that the provider tells apart
_BUSY = 75  # flock -E: the lock wasn't taken in time
_HELD_ELSEWHERE = 76  # another computer holds the run
_HELD_BY_APP = 81  # this computer holds the run, for another of its apps that took it over
_GONE = LOG_GONE  # the run folder no longer exists
_NOT_THIS_FORMAT = 78  # request.json is missing, or not in this version's format
_GOES_ON = 79  # the run goes on, or run.sh may still start
_LAUNCHED = 80  # the run was launched, or taken over: its folder isn't a failed send's any more

# Whether another app of this computer took the run over, once this computer is read as the
# holder. taken_over holds "<computer>/<app>", or nothing: a run taken over by version 0.1.0, or
# by a provider without an app, is every app's. So is one whose text names another computer: its
# takeover was cut before it held the run, or version 0.1.0 took the run over since. A provider
# without an app acts for the whole computer. $1: the run folder; $2: this computer; $3: its app.
OTHER_APP = """chpc_other_app() {
  [ -n "$3" ] || return 1
  case $(cat "$1/taken_over" 2>/dev/null) in "$2/$3") return 1;; "$2/"*) return 0;; esac
  return 1
}
"""

# Refuse a cancel of a run that another computer, or another app of this one, holds: exit 0 without
# the run folder, then the codes of _taken_error. $d: the run folder; $4: this computer; $5: its
# app, or nothing. Needs OTHER_APP.
CANCEL_HELD = f"""[ -d "$d" ] || exit 0
holder=$(cat "$d/holder" 2>/dev/null)
[ -z "$holder" ] || [ "$holder" = "$4" ] ||
  {{ printf '%s\\n' "$holder" >&2; exit {_HELD_ELSEWHERE}; }}
[ -z "$holder" ] || ! chpc_other_app "$d" "$4" "$5" || exit {_HELD_BY_APP}
"""

# A run that has ended, or whose session is gone, is left as it is. Otherwise mark the cancel, then
# TERM run.sh, which passes it on to watch.py: while it lives, it alone sends TERM to the command,
# and writes canceled if the cancel came before the command's end. Without run.sh, TERM goes to
# watch.py; without watch.py either (killed too, or a folder of version 0.1.0), to the session,
# unless what goes on got one already: a second TERM would break the save of a solver. term_sent
# says that it did: who sends TERM makes term_sending just before, and term_sent just after.
# term_sending alone leaves a doubt, as its maker was killed between the two. So does an earlier
# cancel without term_sent: it was cut, or an older app's, which sends TERM without a word. In
# doubt, a grace comes first: a command that got TERM saves its results meanwhile, and one that goes
# on gets TERM then. The time of term_sending tells a new doubt, whose grace starts again. Two
# cancels at once take turns, under a lock on cancel_requested. A folder whose watch.py doesn't
# write term_sent is an older version's: there, only the cancel that made cancel_requested sends
# TERM, once. A run.sh or a watch.py killed with the TERM in its hands leaves the command without
# one: it is sent again at once. The grace counts from the moment when this cancel sees term_sent,
# whoever sent TERM: a KILL just after it would break the save too. A run.sh whose watch.py was
# killed has its own doubt, of KILL_AFTER_S: the cancel waits for its TERM. Whatever is left in the
# session then gets KILL; canceled and exit_code are written here, as run.sh can't. A command that
# had ended keeps its own code, in command_ended. Two cancels can write at once: each has files of
# its own to move.
# Without a pid, run.sh hasn't trapped TERM yet: it reads cancel_requested before the
# command starts. It may write pid and pass that read before the mark: pid is read again.
# A run that another computer holds is refused first, before any mark. That check doesn't take
# the run folder's lock: the copy of a run that goes on holds it until its stream ends, and a
# cancel can't wait for it. A takeover between the check and TERM gets a canceled run, as one
# just after the cancel does.
# $1: the run folder; $2: the grace, in tenths of a second; $3: the wait after KILL, the same;
# $4: this computer; $5: its app, or nothing.
_CANCEL = (
    ALIVE
    + OTHER_APP
    + f"""umask 077
d=$1
{CANCEL_HELD}[ -e "$d/exit_code" ] && exit 0
[ ! -e "$d/slurm" ] || {{ echo "{OTHER_KIND}" >&2; exit 1; }}
# first: it alone made the file, also when two cancels cross
first=
chpc_ask() {{
  if (set -C; : > "$d/cancel_requested") 2>/dev/null; then first=1
  else touch "$d/cancel_requested" || exit 1; fi
}}
if ! pid=$(cat "$d/pid" 2>/dev/null); then
  chpc_ask
  pid=$(cat "$d/pid" 2>/dev/null) || exit 0
fi
case $pid in ''|0|*[!0-9]*) echo "The pid file holds no process ID" >&2; exit 1;; esac
boot=$(cat /proc/sys/kernel/random/boot_id 2>/dev/null)
[ "$(cat "$d/boot_id" 2>/dev/null)" = "$boot" ] || exit 0
chpc_alive "$d" "$pid" || exit 0
chpc_ask
notes=; ! grep -qsF {TERM_SENT} "$d/watch.py" || notes=1
chpc_told() {{ if [ -n "$notes" ]; then [ -e "$d/{TERM_SENT}" ]; else [ -z "$first" ]; fi; }}
chpc_time() {{ stat -c %y "$d/{TERM_SENDING}" 2>/dev/null || :; }}
# 1: another TERM may have been sent since the time in `seen`
chpc_tell_session() {{ (
  # without the lock, such as on a broken file system: two TERMs are better than a KILL with none
  command exec 9>> "$d/cancel_requested" && flock -w 5 9 || :
  ! chpc_told && chpc_goes_on "$pid" || exit 0
  [ "$(chpc_time)" = "$seen" ] || exit 1
  [ -z "$notes" ] || touch "$d/{TERM_SENDING}" 2>/dev/null
  ! pkill -TERM -s "$pid" || touch "$d/{TERM_SENT}" 2>/dev/null || :
) }}
chpc_watches() {{
  watch=$(cat "$d/watch_pid" 2>/dev/null) && chpc_lives "$watch" &&
    pgrep -s "$pid" | grep -qx "$watch"
}}
# to: the process that passes TERM on; session, once it got TERM; or doubt
chpc_tell() {{
  if chpc_lives "$pid" && kill -TERM "$pid" 2>/dev/null; then to=$pid
  elif chpc_watches && kill -TERM "$watch" 2>/dev/null; then to=$watch
  else
    i=0; to=session; seen=$(chpc_time)
    if [ -n "$notes" ] && {{ [ -n "$seen" ] || [ -z "$first" ]; }}; then to=doubt
    else chpc_tell_session || to=doubt
    fi
  fi
}}
wait_session() {{
  i=0
  while chpc_goes_on "$pid" && [ "$i" -lt "$1" ]; do sleep 0.1; i=$((i + 1)); done
}}
i=0
seen=$(chpc_time)
told=; ! chpc_told || told=1
chpc_tell
while chpc_goes_on "$pid"; do
  if [ "$i" -ge "$2" ]; then
    # seen here first: TERM has just been sent
    if chpc_told && [ -z "$told" ]; then told=1; i=0
    elif chpc_told || [ -z "$notes" ]; then break
    elif [ "$to" = doubt ]; then i=0; to=session; chpc_tell_session || to=doubt
    elif [ "$to" != "$pid" ] || [ -z "$(chpc_time)" ] || chpc_watches ||
      [ "$i" -ge $(($2 + {_DOUBT_OF_RUN_SH_S} * 10)) ]; then break
    fi
  fi
  sleep 0.1; i=$((i + 1))
  if chpc_told; then [ -n "$told" ] || {{ told=1; i=0; }}
  elif [ -n "$notes" ]; then
    # term_sent went away: what the command left gets its own TERM soon, and a grace from there
    [ -z "$told" ] || {{ told=; i=0; }}
    now=$(chpc_time); [ "$now" = "$seen" ] || {{ seen=$now; i=0; }}
    [ "$to" = session ] || [ "$to" = doubt ] || chpc_lives "$to" || chpc_tell
  fi
done
chpc_goes_on "$pid" && pkill -KILL -s "$pid"
wait_session "$3"
[ -e "$d/exit_code" ] && exit 0
code=$(cat "$d/command_ended" 2>/dev/null) || {{
  code={EXIT_KILLED}
  echo 1 > "$d/canceled.cancel.$$" && mv -f "$d/canceled.cancel.$$" "$d/canceled" || exit 1; }}
echo "$code" > "$d/exit_code.cancel.$$" && mv -f "$d/exit_code.cancel.$$" "$d/exit_code" &&
  echo {FolderState.ended.value} > "$d/state.cancel.$$" && mv -f "$d/state.cancel.$$" "$d/state"
"""
)

# After the end, the log is complete: tail ends at its end. Before, tail follows it until
# run.sh ends. After a reboot, or once run.sh is gone, the pid may be another process's: the
# log is complete too. Without a pid or a log, the run has not started. With a log alone, a run.sh
# of version 0.1.0 runs the command without its pid: nothing tells its end, which is an error.
# tail -c +K starts at byte K, counted from 1.
# $1: the run folder; $2: the first byte to send, from 1.
_FOLLOW = (
    ALIVE
    + f"""d=$1; from=$2
gone() {{ [ -d "$d" ] || exit {LOG_GONE}; }}
"""
    + """whole() {
  [ -e "$d/run/log" ] || { gone; exit 0; }
  exec tail -c "+$from" -- "$d/run/log"
}
gone
boot=$(cat /proc/sys/kernel/random/boot_id 2>/dev/null)
if [ -e "$d/exit_code" ] || [ "$(cat "$d/boot_id" 2>/dev/null)" != "$boot" ]; then whole; fi
[ -e "$d/pid" ] || [ -e "$d/run/log" ] || whole
pid=$(cat "$d/pid") || exit 1
case $pid in ''|0|*[!0-9]*) echo "The pid file holds no process ID" >&2; exit 1;; esac
chpc_alive "$d" "$pid" || whole
chpc_lives "$pid" || whole
# run.sh puts its pid on the disk before it makes the log, which can take long. tail would follow a
# log that comes after it, then exit with 1 for having missed it at first
until [ -e "$d/run/log" ]; do chpc_lives "$pid" || whole; sleep 0.1; done
# tail takes a zombie for a live process, and nothing may reap run.sh: tail watches a process that
# this shell reaps. It ends with this shell too, which a drop of the connection can kill
{ while chpc_lives "$pid" && chpc_lives "$$"; do sleep 1; done; } </dev/null >/dev/null 2>&1 &
watch=$!
tail -c "+$from" -F --pid="$watch" -- "$d/run/log" &
follow=$!
trap 'kill "$watch" "$follow" 2>/dev/null; exit 143' TERM INT HUP
wait "$follow"
code=$?
kill "$watch" 2>/dev/null
exit "$code"
"""
)


# Each folder of the workspace, by name, then its files that the listing reads, each "-" when
# missing or "+" and its text. NUL ends each field: a name may hold any byte but NUL, and a
# file's NULs are left out, so that a damaged file never shifts the fields that follow.
# $1: the workspace.
_STORED = r"""[ -d "$1" ] || exit 0
for d in "$1"/*; do
  { [ -d "$d" ] && [ ! -L "$d" ]; } || continue
  printf '%s\0' "${d##*/}"
  for f in request.json holder retrieved taken_over; do
    if [ -f "$d/$f" ]; then printf +; tr -d '\000' < "$d/$f"; else printf -; fi
    printf '\0'
  done
done
"""
_STORED_FIELDS = 5  # the name, then request.json, holder, retrieved and taken_over

# The disk space of each entry of the workspace: "+" when du read it whole, else "-", its size in
# KB, a space, its name when _STORED lists it, .inputs for the inputs kept, and a NUL. An entry
# that goes meanwhile is left out. $1: the workspace.
_SIZES = (
    r"""[ -d "$1" ] || exit 0
for e in "$1"/* "$1"/.[!.]* "$1"/..?*; do
  [ -e "$e" ] || [ -L "$e" ] || continue
  read=+
  s=$(du -sk -- "$e" 2>/dev/null) || { [ -e "$e" ] || continue; read=-; }
  s=${s%%[!0-9]*}
  n=${e##*/}
  case $n in """
    f"{KEPT_INPUTS}|{KEPT_INPUTS}.removed.*) n={KEPT_INPUTS}"
    r""" ;; .*) n= ;; esac
  { [ -d "$e" ] && [ ! -L "$e" ]; } || n=
  printf '%s%s %s\0' "$read" "${s:-0}" "$n"
done
"""
)

# Remove the inputs kept in $1: those of the studies whose keys the standard input has, a line
# each, or all of them for an empty line. A send can add one meanwhile, and rm would then find a
# folder that isn't empty: under another name, no send finds it. rm also removes what a removal cut
# before its end left. Another removal can take the folder just before mv.
_REMOVE_KEPT = """while IFS= read -r key; do
  d=$1${key:+/$key}
  [ ! -e "$d" ] || mv -- "$d" "$1.removed.$$.$key" || [ ! -e "$d" ] || exit 1
done
rm -rf -- "$1".removed.* || exit 1
rmdir -- "$1" 2>/dev/null || :  # once its last study is gone
"""

# Run $2 on the workspace $3 for $1 seconds at most. du writes nothing until it ends, so it
# outlives a lost connection, or the kill of this shell: timeout then stops it. The exit keeps
# the shell from becoming timeout itself, which the kill would end before du.
_LIMITED = 'timeout "$1" sh -c "$2" sh "$3"; exit $?'


# Run the command that follows under the run folder's lock, once the folder is there. The lock
# is the kernel's: it ends with the processes that hold it, so a dropped connection never
# leaves it taken. Another app may remove the folder between the test and flock: flock then
# can't open the lock, and the folder is gone. $1: the run folder; $2: the wait for the lock,
# in seconds; then the command.
_LOCKED = f"""umask 077
d=$1; w=$2; shift 2
[ -d "$d" ] || exit {_GONE}
flock -w "$w" -E {_BUSY} "$d/lock" "$@"
code=$?
[ "$code" -eq 0 ] || [ -d "$d" ] || exit {_GONE}
exit "$code"
"""

_REFRESH_S = 90  # what tens of thousands of folders take on NFS

# The run's holder, retrieved and taken_over, each "-" when missing or "+" and its text, a NUL
# after each, then each file of its working folder as "<size> <name>" and a NUL. $1: the run folder;
# $2: slurm_remote.py on a cluster, whose login node can miss files that a compute node wrote.
_RESULTS = rf"""d=$1
[ -d "$d" ] || exit {_GONE}
[ -z "$2" ] || python3 -c "$2" refresh "$d" || exit 1
for f in holder retrieved taken_over; do
  if [ -f "$d/$f" ]; then printf +; tr -d '\000' < "$d/$f"; else printf -; fi
  printf '\0'
done
cd "$d/{RESULTS}" || exit 1
find . -type f -printf '%s %P\0'
"""

# Run the command that follows, a tar of a run that goes on: its exit code 1 says that a file
# changed while tar read it, which a copy accepts.
_CHANGING = """"$@"
code=$?
[ "$code" -ne 1 ] || code=0
exit "$code"
"""

# Under the lock: run the command that follows if this computer holds the run, as the remote
# tar of a retrieval. Otherwise print the holder. $1: the run folder; $2: this computer; $3: its
# app, or nothing.
_IF_HOLDER = (
    OTHER_APP
    + f"""d=$1; me=$2; app=$3; shift 3
[ -d "$d" ] || exit {_GONE}
holder=$(cat "$d/holder" 2>/dev/null)
[ "$holder" = "$me" ] || {{ printf '%s\n' "$holder" >&2; exit {_HELD_ELSEWHERE}; }}
! chpc_other_app "$d" "$me" "$app" || exit {_HELD_BY_APP}
exec "$@"
"""
)

# Under the lock: print request.json, then make this computer the holder, if request.json is
# in this version's format: its version line is the one that to_versioned_json writes. A
# removal may have taken the lock first. taken_over comes before the holder, and only once both
# texts are written, which a full disk refuses: the send that made the folder, when it
# fails later, leaves it to the session that took the run over, also one of its own computer.
# $1: the run folder; $2: this computer; $3: the text of taken_over (OTHER_APP).
_TAKE_OVER = f"""umask 077
d=$1
[ -d "$d" ] || exit {_GONE}
cat -- "$d/request.json" || exit {_NOT_THIS_FORMAT}
grep -qxE '  "format_version": ({FORMAT_CHOICE}),' "$d/request.json" ||
  exit {_NOT_THIS_FORMAT}
printf '%s\\n' "$2" > "$d/holder.tmp" && printf '%s' "$3" > "$d/taken_over.tmp" &&
  mv -f "$d/taken_over.tmp" "$d/taken_over" && mv -f "$d/holder.tmp" "$d/holder"
"""

# Under the lock: remove the run folder, if this computer holds the run, and the run can't go on.
# A folder whose request.json isn't in this version's format is never removed: nothing proves
# that the companion made it. Without exit_code, the run goes on while its session does, or
# while run.sh may still start: launched without pid, a start that hasn't died, and no cancel that
# it would read. run.sh writes pid under this lock: once the folder is removed, it finds it gone
# and starts nothing.
# The folder is moved to a hidden name first, then removed. A file written by its path meanwhile,
# such as run.sh's last state, or the lock that another command opens, can't land in it then:
# rm would find the folder not empty. The remote tar of a send that was cut works in the folder,
# not by its path, and can write for a moment more: rm is tried 10 times at most. A hidden folder
# left by a removal that failed goes first.
# The run's cgroup goes too, if run.sh was killed before it removed it: rmdir removes only an
# empty one, and a process left in it keeps it.
# An attempt that never wrote a pid, or that was taken over, leaves its NEVER_SENT file:
# the computer that sends it can be between two tries, and would make it again. Its own failed
# send leaves none, unless the run was canceled. The files older than NEVER_SENT_DAYS go: no send
# lasts that long. A full disk can refuse a new file: the folder's run.sh takes its
# name then, by a hard link, or once the folder is moved where the file system has none.
# $1: the run folder; $2: this computer; $3: never-launched for the folder of a failed send,
# which is kept once a computer has launched the run or taken it over; $4: this computer's app,
# or nothing; $5: slurm_remote.py on a SLURM cluster, which tells whether a run of SLURM goes on, or
# nothing.
_REMOVE = (
    ALIVE
    + OTHER_APP
    + START_DIED
    + f"""d=$1; me=$2
[ -d "$d" ] || exit 0
grep -qxE '  "format_version": ({FORMAT_CHOICE}),' "$d/request.json" \
  2>/dev/null || exit {_NOT_THIS_FORMAT}
holder=$(cat "$d/holder" 2>/dev/null)
[ "$holder" = "$me" ] || {{ printf '%s\\n' "$holder" >&2; exit {_HELD_ELSEWHERE}; }}
! chpc_other_app "$d" "$me" "$4" || exit {_HELD_BY_APP}
for f in launched taken_over; do
  [ "$3" = any ] || [ ! -e "$d/$f" ] || exit {_LAUNCHED}
done
if [ -e "$d/slurm" ]; then
  if [ -n "$5" ]; then python3 -c "$5" over "$d" || exit "$?"
  elif [ ! -e "$d/exit_code" ]; then echo "{OTHER_KIND}" >&2; exit 1; fi
elif [ ! -e "$d/exit_code" ]; then
  if pid=$(cat "$d/pid" 2>/dev/null); then
    case $pid in ''|0|*[!0-9]*) ;; *)
      boot=$(cat /proc/sys/kernel/random/boot_id 2>/dev/null)
      if [ "$(cat "$d/boot_id" 2>/dev/null)" = "$boot" ] && chpc_alive "$d" "$pid"; then
        exit {_GOES_ON}
      fi
    esac
  elif [ -e "$d/launched" ] && [ ! -e "$d/cancel_requested" ] && ! chpc_start_died "$d"; then
    exit {_GOES_ON}
  fi
fi
[ ! -f "$d/cgroup" ] || rmdir -- "$(cat "$d/cgroup")" 2>/dev/null || :
m=
if [ -e "$d/cancel_requested" ] || [ "$3" = any ]; then
  if {{ [ ! -e "$d/pid" ] && [ ! -e "$d/exit_code" ]; }} || [ -e "$d/taken_over" ]; then
    find "$(dirname -- "$d")/." -maxdepth 1 -type f -name '{NEVER_SENT}*' \
      -mtime +{NEVER_SENT_DAYS} -exec rm -f -- {{}} + 2>/dev/null || :
    m=$(dirname -- "$d")/{NEVER_SENT}$(basename -- "$d")
    (: > "$m") 2>/dev/null ||
      {{ ln -f -- "$d/run.sh" "$m" && touch -- "$m"; }} 2>/dev/null || :
  fi
fi
t=$(dirname -- "$d")/.removing-$(basename -- "$d")
{{ [ ! -e "$t" ] || rm -rf -- "$t"; }} && mv -- "$d" "$t" || exit 1
[ -z "$m" ] || [ -e "$m" ] || {{ mv -f -- "$t/run.sh" "$m" && touch -- "$m"; }} 2>/dev/null || :
n=1
while [ "$n" -lt 10 ] && ! rm -rf -- "$t" 2>/dev/null; do n=$((n + 1)); sleep 0.2; done
rm -rf -- "$t"
"""
)

# Under the lock, on the machine's python3, as old as 3.6: add the retrieval on standard input
# to retrieved. A retrieved of another version, or damaged, is left as it is.
# $1: the run folder; $2: the format version.
_RECORD = """import json, os, sys
os.umask(0o077)
folder, version = sys.argv[1], int(sys.argv[2])
path = os.path.join(folder, "retrieved")
if not os.path.isdir(folder):
    sys.exit("The run folder no longer exists.")
try:
    with open(path) as file:
        data = json.load(file)
except FileNotFoundError:
    data = {"format_version": version, "retrievals": []}
except ValueError:
    data = None
if not (
    isinstance(data, dict)
    and data.get("format_version") == version
    and isinstance(data.get("retrievals"), list)
):
    sys.exit("retrieved is damaged, or of another version: it is left as it is.")
data["retrievals"].append(json.load(sys.stdin))
with open(path + ".tmp", "w") as file:
    json.dump(data, file, indent=2)
    file.write("\\n")
os.replace(path + ".tmp", path)
"""


def utc_now() -> datetime:
    """Return the time now, in UTC: a provider's clock unless its caller gives another."""
    return datetime.now(timezone.utc)


class RunFolderProvider(abc.ABC):
    """What the providers share whose machine a transport reaches: the run folder and its files.

    It sends a run, lists the stored ones, retrieves them, takes them over and removes them. How a
    run starts, how its state is read and how it is canceled depend on the machine.
    """

    #: the script that tells whether a run without a ``pid`` goes on, and that makes the machine see
    #: each file of the results: none on a plain machine
    over_script: ClassVar[str] = ""

    def __init__(  # noqa: PLR0913 (each setting is a keyword argument with a default)
        self,
        machine: Machine,
        transport: Transport,
        *,
        computer: Optional[str] = None,
        app: Optional[str] = None,
        timeout: float = 30,
        cancel_grace: float = CANCEL_GRACE_S,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        """Run on ``machine`` through ``transport``."""
        self.machine = machine
        self.transport = transport
        self.computer = computer if computer is not None else platform.node()
        self.app = app
        self.timeout = timeout
        self.cancel_grace = cancel_grace
        self._clock = clock

    @abc.abstractmethod
    def check(self, request: RunRequest) -> None:
        """Refuse a request that this machine can't run, as ``Provider.check`` says."""

    @abc.abstractmethod
    def cores(self) -> int:
        """Return the number of the machine's cores that runs may use."""

    @abc.abstractmethod
    def free_cores(self) -> Optional[CoreCount]:
        """Return the machine's cores and the free ones, or ``None`` when it books none."""

    @abc.abstractmethod
    def script(self, attempt: Attempt) -> str:
        """Return the ``run.sh`` that ``send`` writes for ``attempt``."""

    @abc.abstractmethod
    def launch(self, attempt: Attempt) -> RunRef:
        """Start a run that is sent, as ``Provider.launch`` says."""

    @abc.abstractmethod
    def observe(self, refs: Sequence[RunRef]) -> dict[RunRef, ObservedRun]:
        """Return the state of each run, and the computer that holds it."""

    @abc.abstractmethod
    def cancel(self, ref: RunRef) -> None:
        """Stop the run, and return once it has ended."""

    @abc.abstractmethod
    def follow_log(self, ref: RunRef, offset: int = 0) -> tuple[str, ...]:
        """Return the argv that streams the run's log from byte ``offset``."""

    @abc.abstractmethod
    def _make_workspace(self, request: RunRequest) -> None:
        """Make the workspace if it is missing; refuse a request bigger than the machine."""

    def reach(self, *, timeout: Optional[float] = None) -> None:
        """Run ``true`` on the machine: raise a transport error if it doesn't answer.

        ``timeout`` bounds it, the provider's own by default.
        """
        self.transport.run(["true"], timeout=self.timeout if timeout is None else timeout)

    def new_attempt(self, request: RunRequest) -> Attempt:
        """Return the first attempt of a new run of ``request``, with its folder in the workspace.

        The run ID is the request's label, then the provider's clock. Nothing is made on the
        machine.
        """
        return first_attempt(self.machine, request, self._clock())

    def next_attempt(self, previous: Attempt, resources: Resources) -> Attempt:
        """Return the attempt after ``previous``, with ``resources``, in a folder of its own.

        Only the resources change: the machine, the environment, the command and the inputs
        stay those of the run. The folder is ``<run ID>.<number>`` in the workspace. Nothing
        is made on the machine.
        """
        return following_attempt(self.machine, previous, resources)

    def start(
        self,
        attempt: Attempt,
        inputs: Optional[FileList] = None,
        progress: Optional[Callable[[int], None]] = None,
        files: Optional[Mapping[str, bytes]] = None,
    ) -> RunRef:
        """Send the attempt's run with ``send``, then ``launch`` it.

        An error of ``send`` removes the run folder, if the machine answers and nobody took the
        run over. The errors of ``launch`` come after the inputs are sent: the run is
        then ``sent``. Call the two apart to tell them apart.
        """
        self.send(attempt, inputs, progress, files)
        return self.launch(attempt)

    def send(
        self,
        attempt: Attempt,
        inputs: Optional[FileList] = None,
        progress: Optional[Callable[[int], None]] = None,
        files: Optional[Mapping[str, bytes]] = None,
    ) -> None:
        """Make the attempt's run folder and send its inputs, without launching the run.

        ``files`` are the app's files, by their path in the run's working folder
        (``attempt.working_folder``), such as a case file that names the inputs with
        ``machine_path``: they are written there with the folder. The workspace is made if it is
        missing, for the account only. ``progress`` gets the bytes of the inputs sent so far, with
        those that the machine had. A big input that the machine kept from an earlier send isn't
        sent again: the machine copies it. It keeps them up to its ``keep_inputs_gb``.

        Raise ``ValueError`` for an app's file whose path ``app_files`` refuses, before anything
        runs on the machine. Raise ``NotEnoughSpaceError`` when the workspace lacks the space for
        the inputs and the copies of the inputs from earlier runs, before the run folder is made,
        and the errors of ``check_earlier`` for those inputs. Raise ``RunFolderExistsError`` when
        the folder exists: draw a new run ID and try again. Raise ``RunFolderError`` when it can't
        be made, for an attempt canceled or removed since a first try, while an earlier attempt
        goes on, when a later one is on the machine, and when the computer slept more than a day
        before the folder is made. Raise ``InputChangedError`` for an input that changed since
        ``FileList.dated``. Raise ``RequestRefusedError`` when the run takes more cores than the
        machine has, or allows cores that the machine hasn't. A send that fails removes the folder,
        so that a retry starts again from the start. It keeps the folder when a computer took the
        run over meanwhile, also this one again. Once it returns, the run is ``sent``, and waits
        for ``launch``.
        """
        checked = app_files(files or {})
        script = self.script(attempt)
        began = self._clock()
        self._make_workspace(attempt.request)
        earlier = self.check_earlier(attempt.request)
        needed = earlier + (0 if inputs is None else inputs.total)
        kept = self._kept_inputs(attempt.request, earlier)
        sizes = frozenset[int]() if kept is None or inputs is None else kept.sizes(inputs)
        if (inputs is not None or attempt.request.earlier_inputs) and self._make_space(
            kept, needed
        ):
            sizes = frozenset()
        request_file = RequestFile(attempt=attempt, computer=self.computer)
        if self._clock() - began > SEND_LIMIT:
            msg = f"The send of the run {attempt.name} began more than a day ago: send it again."
            raise RunFolderError(msg)

        def create() -> None:
            create_run_folder(
                self.transport,
                request_file,
                script,
                timeout=self.timeout,
                files=checked,
                slurm=bool(self.over_script),
                send_id=kept.send_id if kept is not None and sizes else None,
            )

        try:
            create()
        except (AttemptRefusedError, RunFolderExistsError):
            raise
        except RunFolderError:
            if kept is None:
                raise
            # the account's quota can be full, which the free space of the disk doesn't say
            kept.empty()
            sizes = frozenset()
            create()
        folder = attempt.folder
        try:
            if inputs is not None:
                self._send_inputs(folder, inputs, kept, sizes, progress)
            self._run_or_fail(_SENT, folder, "The run folder couldn't be marked sent")
        except BaseException:
            self._remove_quietly(folder)
            raise

    def _kept_inputs(self, request: RunRequest, reserved: int) -> Optional[KeptInputs]:
        """Return the inputs that the machine keeps; none on this computer, where all is local.

        ``reserved`` are the bytes that the run still copies at its start, from earlier runs.
        """
        if isinstance(self.machine.kind, Local):
            return None
        most = self.machine.keep_inputs_gb * _BYTES_PER_GB
        study = study_text(request.input_folder, self.computer)
        workspace = self.machine.workspace
        return KeptInputs(self.transport, workspace, study, most, self.timeout, reserved)

    def _make_space(self, kept: Optional[KeptInputs], needed: int) -> bool:
        """Check the free space of a run; return whether the inputs kept had to go for it."""
        workspace = self.machine.workspace
        try:
            check_free_space(self.transport, workspace, needed, timeout=self.timeout)
        except NotEnoughSpaceError:
            if kept is None:
                raise
            # a run comes before the inputs kept for the next ones
            kept.empty()
            check_free_space(self.transport, workspace, needed, timeout=self.timeout)
            return True
        return False

    def _send_inputs(
        self,
        folder: PurePosixPath,
        inputs: FileList,
        kept: Optional[KeptInputs],
        sizes: frozenset[int],
        progress: Optional[Callable[[int], None]],
    ) -> None:
        """Send the inputs that the machine doesn't have, then let it keep the big ones."""
        if kept is None:
            self.transport.send_tar(inputs.local_files(), folder, progress)
            return
        rest = kept.take(folder, inputs, sizes, progress)
        here = last = inputs.total - rest.total

        def report(done: int) -> None:
            nonlocal last
            last = here + done
            if progress is not None:
                progress(last)

        try:
            self.transport.send_tar(rest.local_files(), folder, report)
        except TransferError:
            # the disk or the quota can be full: the next try has the space of the inputs kept
            kept.empty()
            raise
        # it can cancel the send, as in the stream
        kept.keep(folder, inputs, rest, lambda: report(last - here))

    def check_earlier(self, request: RunRequest) -> int:
        """Check that the machine can copy the request's inputs from earlier runs; return bytes.

        Each earlier run is on the machine and has ended, and each path is there, with no link
        on its way nor a link in it that leads out of it. One command runs on the machine,
        without one for a request that names none. Raise ``EarlierRunGoneError``, a
        ``RemoteCopyGoneError``, for an earlier run folder that is gone, and
        ``RequestRefusedError`` with the reason for the others. ``run.sh`` checks them again
        before it copies. A walk of a very large folder may pass the provider's ``timeout``:
        ``CommandTimeoutError``.
        """
        earlier = tuple(dict.fromkeys(request.earlier_inputs))
        if not earlier:
            return 0
        names = [name for one in earlier for name in (str(one.folder), str(one.path))]
        completed = self.transport.run(
            ["sh", "-c", _EARLIER_SIZE, "sh", *names], timeout=self.timeout
        )
        if completed.returncode == EARLIER_GONE:
            folder = PurePosixPath(decode_output(completed.stdout))
            raise EarlierRunGoneError(RunRef(machine=self.machine.name, folder=folder))
        size = decode_output(completed.stdout).strip()
        if completed.returncode != 0 or not size.isdigit():
            msg = (
                "The inputs from earlier runs can't be copied: "
                f"{decode_output(completed.stderr).strip()}"
            )
            raise RequestRefusedError(msg)
        return int(size) * _BYTES_PER_KB

    def _run_or_fail(self, script: str, folder: PurePosixPath, message: str) -> None:
        completed = self.transport.run(
            ["sh", "-c", script, "sh", str(folder)], timeout=self.timeout
        )
        if completed.returncode != 0:
            msg = f"{message}: {decode_output(completed.stderr)}"
            raise ProviderError(msg)

    def states(self, refs: Sequence[RunRef]) -> dict[RunRef, RunState]:
        """Return the execution state of each run, read from the run folders in one command.

        A run whose line can't be read is left out, and logged: its last known state stays.
        Raise ``ProviderError`` when the command itself fails, such as without ``sh``.
        """
        return {ref: observed.state for ref, observed in self.observe(refs).items()}

    def wait(self, ref: RunRef, *, poll: float = 1, timeout: Optional[float] = None) -> RunState:
        """Read the run's state every ``poll`` seconds, and return it once the run has ended.

        A run that is ``unknown``, such as one whose folder is gone, is returned at once. A run that
        waits for its cores keeps waiting: ``wait`` never launches it. Raise ``TimeoutError`` after
        ``timeout`` seconds, with the last state seen; the run goes on. A transport error is raised
        as it is: the run goes on too, and a later ``wait`` finds it.
        """
        return wait_for_end(self, ref, poll=poll, timeout=timeout)

    def _cancel(self, ref: RunRef, command: Sequence[str], *, timeout: float) -> None:
        """Run the command that cancels the run, and raise its errors."""
        completed = self.transport.run(command, timeout=timeout)
        taken = _taken_error(self, ref, completed.returncode, decode_output(completed.stderr))
        if taken is not None:
            raise taken
        if completed.returncode != 0:
            msg = f"The run in {ref.folder} couldn't be canceled: "
            raise ProviderError(msg + decode_output(completed.stderr))

    def take_over(self, ref: RunRef) -> Attempt:
        """Make this computer hold the run, and return its attempt, read from ``request.json``.

        One command reads ``request.json`` and changes the holder, under the run folder's lock:
        never during a retrieval. Taking over a run that this computer holds keeps its holder, and
        gives the run to ``app``, or to every app of this computer without one.
        Raise ``RunBusyError`` when the lock isn't free within ``timeout``,
        ``RemoteCopyGoneError`` when the folder is gone, and ``UnreadableError``
        (``NewerFormatError`` for a newer version) when ``request.json`` is missing or not in
        this version's format: the run is then left as it is.
        """
        folder = ref.folder
        taker = "" if self.app is None else f"{self.computer}/{self.app}"
        taken = run_locked(
            self, ref, ["sh", "-c", _TAKE_OVER, "sh", str(folder), self.computer, taker]
        )
        text = decode_output(taken.stdout)
        if taken.returncode == _NOT_THIS_FORMAT:
            # left as it is: say why, a newer version's run first
            try:
                from_versioned_json(text, RequestFile, REQUEST_FORMAT)
            except UnreadableError as error:
                if isinstance(error, NewerFormatError):
                    raise
                msg = f"The run in {folder} can't be taken over: request.json: {error}"
                raise UnreadableError(msg) from error
            msg = (
                f"The run in {folder} can't be taken over: its request.json isn't written as "
                f"format {FORMATS} is."
            )
            raise UnreadableError(msg)
        if taken.returncode != 0:
            msg = f"The run in {folder} couldn't be taken over: {decode_output(taken.stderr)}"
            raise ProviderError(msg)
        return from_versioned_json(text, RequestFile, REQUEST_FORMAT).attempt

    def retrieve(
        self,
        ref: RunRef,
        files: Sequence[RemoteFile],
        destination: Path,
        *,
        progress: Optional[Callable[[int], None]] = None,
    ) -> None:
        """Retrieve ``files`` of the run into ``destination``, if this computer holds the run.

        The remote ``tar`` runs under the run folder's lock, once the holder is checked: no
        other app retrieves the run, or takes it over, until the stream ends. Then
        ``retrieved`` records the files in place, once they are on this computer's disk: a power
        cut never leaves a file recorded and incomplete. Raise ``OSError`` when the disk refuses:
        the files are in place, and not recorded. Raise ``RunTakenOverError``
        when another computer, or another app of this one, holds the run, ``RunBusyError`` when the
        lock isn't free within ``timeout``, and ``RemoteCopyGoneError`` when the folder is gone:
        nothing is then written into ``destination``. The other errors are those of
        ``transfers.retrieve``.
        """
        try:
            self._receive(ref, files, destination, progress)
        except PartlyRetrievedError as partly:
            try:
                self._record(ref, partly.retrieved, destination)
            except OSError as error:  # not recorded: they come again
                _LOGGER.warning("The retrieval from %s wasn't recorded: %s", ref.folder, error)
            raise
        self._record(ref, [file.name for file in files], destination)

    def results(self, ref: RunRef) -> RunResults:
        """Return the files that the run wrote in its working folder, read in one command.

        Raise ``RemoteCopyGoneError`` when the run folder is gone, and ``ProviderError`` when
        its files can't be listed. A ``retrieved`` that can't be read is in ``problem``.
        """
        completed = self.transport.run(
            ["sh", "-c", _RESULTS, "sh", str(ref.folder), self.over_script],
            # a cluster asks its file server for each folder
            timeout=self.timeout + (_REFRESH_S if self.over_script else 0),
        )
        if completed.returncode == _GONE:
            raise RemoteCopyGoneError(ref)
        if completed.returncode != 0:
            msg = f"The results in {ref.folder} couldn't be listed: "
            raise ProviderError(msg + decode_output(completed.stderr))
        holder, retrieved, taken_over, listing = completed.stdout.split(b"\0", 3)
        retrievals, problem = read_retrievals(retrieved)
        return RunResults(
            files=parse_listing(listing),
            holder=read_holder(holder),
            retrieved=retrievals,
            problem=problem,
            other_app=held_by_other_app(
                self.computer, self.app, read_holder(holder), read_holder(taken_over) or ""
            ),
        )

    def copy(
        self,
        ref: RunRef,
        files: Sequence[RemoteFile],
        destination: Path,
        *,
        progress: Optional[Callable[[int], None]] = None,
    ) -> None:
        """Copy ``files`` of a run that goes on into ``destination``, if this computer holds it.

        The copy shows the files as they are now: a file that the run writes meanwhile can
        come incomplete. ``retrieved`` doesn't record it. It raises as ``retrieve`` does.
        """
        self._receive(ref, files, destination, progress, changing=("sh", "-c", _CHANGING, "sh"))

    def _receive(
        self,
        ref: RunRef,
        files: Sequence[RemoteFile],
        destination: Path,
        progress: Optional[Callable[[int], None]],
        changing: Sequence[str] = (),
    ) -> None:
        """Receive ``files`` into ``destination``, under the lock, if this computer holds the run.

        ``changing`` runs the remote ``tar``, such as to accept files that change meanwhile.
        """
        folder = ref.folder
        wrapper = (
            *_locked(self, ref),
            *("sh", "-c", _IF_HOLDER, "sh", str(folder), self.computer, self.app or ""),
            *changing,
        )
        try:
            retrieve_files(
                self.transport,
                folder,
                files,
                destination,
                folder.name,
                progress=progress,
                wrapper=wrapper,
            )
        except TransferError as error:
            holder = error.stderr.strip().splitlines()
            taken = _taken_error(self, ref, error.returncode, holder[-1] if holder else "")
            if taken is not None:
                raise taken from error
            lock_error = _lock_error(ref, error.returncode)
            if lock_error is None:
                raise
            raise lock_error from error

    def remove(self, ref: RunRef) -> None:
        """Remove the run folder from the machine, if this computer holds the run.

        A run folder that is gone already stays so. The removal runs under the run folder's lock:
        never during a retrieval. Raise ``RunTakenOverError`` when another computer, or another app
        of this one, holds the run, ``ProviderError`` when the run goes on (cancel it first),
        ``UnreadableError`` when ``request.json`` is missing or not in this version's format, as
        nothing then proves that ComposeUI HPC made the folder, and ``RunBusyError`` when the lock
        isn't free within ``timeout``. The folder is then kept. An attempt removed before its
        start, or once taken over, can't be sent again.
        """
        _remove(self, ref)

    def remove_failed_send(self, ref: RunRef) -> None:
        """Remove the folder that a send that didn't end well left, if its run is still its own.

        Another computer can have taken the run over and computed it since, and another session
        of this one taken it back: ``remove`` would then remove what they follow, and its
        results. Raise ``KeptRunError`` for a run that was launched or taken over, and the errors
        of ``remove``: the folder is then kept.
        """
        _remove(self, ref, launched=False)

    def _record(self, ref: RunRef, names: Sequence[PurePosixPath], destination: Path) -> None:
        """Add a retrieval of ``names`` by this computer to ``retrieved``, or log why not.

        The files are in place in ``destination`` already, and are put on the disk first. A record
        that the machine refuses, as for a ``retrieved`` that is damaged or of a newer version,
        doesn't fail the retrieval. A transport error is raised: retrieving again is safe.
        """
        retrieval = Retrieval(
            computer=self.computer, retrieved_at=self._clock(), files=tuple(names)
        )
        sync_files((destination.joinpath(*name.parts), destination) for name in names)
        completed = self.transport.run(
            [
                *_locked(self, ref),
                *("python3", "-c", _RECORD, str(ref.folder), str(FORMAT_VERSION)),
            ],
            timeout=2 * self.timeout,
            stdin=to_json(retrieval).encode(),
        )
        if completed.returncode != 0:
            _LOGGER.warning(
                "The retrieval from %s wasn't recorded: %s",
                ref.folder,
                decode_output(completed.stderr),
            )

    def stored_runs(self) -> StoredRuns:
        """Return the run folders of the workspace, read in two commands.

        Each folder is listed, also one that ComposeUI HPC didn't make or that a newer version
        made: it is in ``unreadable``, its ``problem`` says why, and its state isn't read. Each
        list is sorted by name. Raise ``ProviderError`` when the workspace can't be listed.
        """
        workspace = self.machine.workspace
        completed = self.transport.run(
            ["sh", "-c", _STORED, "sh", str(workspace)], timeout=self.timeout
        )
        if completed.returncode != 0:
            msg = f"The runs in {workspace} couldn't be listed: {decode_output(completed.stderr)}"
            raise ProviderError(msg)
        fields = completed.stdout.split(b"\0")
        folders = sorted(
            (
                _stored_run(self, workspace, fields[start : start + _STORED_FIELDS])
                for start in range(0, len(fields) - _STORED_FIELDS + 1, _STORED_FIELDS)
            ),
            key=lambda folder: folder.ref.folder,
        )
        runs = [folder for folder in folders if isinstance(folder, StoredRun)]
        states = self.states([run.ref for run in runs]) if runs else {}
        return StoredRuns(
            runs=tuple(attrs.evolve(run, state=states.get(run.ref)) for run in runs),
            unreadable=tuple(folder for folder in folders if isinstance(folder, UnreadableFolder)),
        )

    def stored_sizes(self, *, timeout: float = SIZES_TIMEOUT_S) -> StoredSizes:
        """Return the disk space that the workspace uses, and that of each folder, in one command.

        ``du`` reads every file's size, so ``timeout`` is longer than the provider's. Past it,
        raise ``CommandTimeoutError``. Raise ``ProviderError`` when the workspace can't be read.
        """
        workspace = self.machine.workspace
        limit = str(math.ceil(timeout) + 1)  # once this computer has given up
        completed = self.transport.run(
            ["sh", "-c", _LIMITED, "sh", limit, _SIZES, str(workspace)], timeout=timeout
        )
        if completed.returncode != 0:
            msg = f"The sizes in {workspace} couldn't be read: {decode_output(completed.stderr)}"
            raise ProviderError(msg)
        total, kept_inputs, complete, folders = 0, 0, True, list[FolderSize]()
        for entry in completed.stdout.split(b"\0")[:-1]:
            amount, _, name = entry.partition(b" ")
            size, whole = int(amount[1:]) * _BYTES_PER_KB, amount.startswith(b"+")
            total += size
            complete = complete and whole
            if name == KEPT_INPUTS.encode():
                kept_inputs += size  # with what a removal that was cut left
            elif name and whole:
                ref = RunRef(machine=self.machine.name, folder=workspace / os.fsdecode(name))
                folders.append(FolderSize(ref=ref, size=size))
        folders.sort(key=lambda folder: folder.ref.folder)
        return StoredSizes(
            total=total, folders=tuple(folders), complete=complete, kept_inputs=kept_inputs
        )

    def kept_inputs(self) -> tuple[KeptStudy, ...]:
        """Return the studies whose inputs the machine keeps, the last used first.

        Raise ``ProviderError`` when the machine can't list them. This computer keeps none.
        """
        if isinstance(self.machine.kind, Local):
            return ()
        try:
            return read_studies(self.transport, self.machine.workspace, self.timeout)
        except KeptInputsError as error:
            msg = f"The inputs kept on {self.machine.name} couldn't be read: {error}"
            raise ProviderError(msg) from error

    def remove_kept_inputs(self, studies: Optional[Iterable[KeptStudy]] = None) -> None:
        """Remove the inputs that the machine keeps for the next runs, which send them again.

        ``studies`` are those of ``kept_inputs`` to remove: an input that another study shares
        stays for that one. Without ``studies``, all the inputs go. It can be called at any
        moment: each run has its own copy, and a send that no longer finds an input sends it. Raise
        ``ProviderError`` when they can't be removed.
        """
        keys = [""] if studies is None else [study.key for study in studies]
        store = self.machine.workspace / KEPT_INPUTS
        completed = self.transport.run(
            ["sh", "-c", _REMOVE_KEPT, "sh", str(store)],
            timeout=self.timeout,
            stdin="".join(f"{key}\n" for key in keys).encode(),
        )
        if completed.returncode != 0:
            msg = f"The inputs in {store} couldn't be removed: {decode_output(completed.stderr)}"
            raise ProviderError(msg)

    def _remove_quietly(self, folder: PurePosixPath) -> None:
        """Remove the folder of a send that failed, if the machine answers.

        It is kept once a computer took the run over, this one included, or launched it: the
        send can fail here once the machine has marked the run ``sent``, such as when this
        computer slept before the answer.
        """
        ref = RunRef(machine=self.machine.name, folder=folder)
        with contextlib.suppress(TransportError, ProviderError, UnreadableError):
            _remove(self, ref, launched=False)


class PlainProvider(RunFolderProvider):
    """Starts runs on a plain machine with ``run.sh``, and reads their states from its files.

    ``computer`` names this computer in each run's ``request.json``. ``timeout`` bounds each
    command, and the wait for ``run.sh`` to start. ``cancel_grace`` is the time a canceled
    run gets to end after ``TERM``, before ``KILL``. ``clock`` gives the time of each
    observation. ``windows`` says that this computer runs Windows, where the local machine
    refuses its runs here: ``provider_for`` makes the provider that runs them.

    ``app`` names this app among those of this computer, such as by the file of its records. The
    runs that it takes over are then its own: another app of this computer that has a name can't
    retrieve, cancel or remove them, until it takes them over. ``None`` acts for the whole
    computer, and takes a run over for all its apps.
    """

    def __init__(  # noqa: PLR0913 (each setting is a keyword argument with a default)
        self,
        machine: Machine,
        transport: Transport,
        *,
        computer: Optional[str] = None,
        app: Optional[str] = None,
        timeout: float = 30,
        cancel_grace: float = CANCEL_GRACE_S,
        clock: Callable[[], datetime] = utc_now,
        windows: bool = sys.platform == "win32",
    ) -> None:
        """Run on ``machine`` through ``transport``; ``windows`` says that this computer is."""
        super().__init__(
            machine,
            transport,
            computer=computer,
            app=app,
            timeout=timeout,
            cancel_grace=cancel_grace,
            clock=clock,
        )
        self._windows = windows

    @override
    def check(self, request: RunRequest) -> None:
        """Refuse a request that this machine can't run.

        It may be for another machine, need an environment the machine lacks, take more cores
        than the machine's list holds, or allow cores that aren't in it. For a machine with
        ``ALL_CORES``, ``send`` reads the cores on the machine, before it sends the inputs. On
        Windows, the local machine refuses every request: ``provider_for`` makes its provider.
        """
        check_request(self.machine, request)
        # last: the request's own errors say more, and are the same on each system
        if self._windows and isinstance(self.machine.kind, Local):
            msg = (
                f"{self.machine.name} is this computer, which runs Windows: a PlainProvider "
                f"needs Linux. Make its provider with provider_for."
            )
            raise RequestRefusedError(msg)

    @override
    def cores(self) -> int:
        """Return the number of the machine's cores that runs may use.

        For a core list, its length, without a command. For ``ALL_CORES``, the cores that the
        account's processes may use, read on the machine as the booking reads them. Raise
        ``ProviderError`` when they can't be read.
        """
        cores = machine_cores(self.machine)
        if cores is not ALL_CORES:
            return len(cores)
        completed = self.transport.run(list(_NPROC), timeout=self.timeout)
        count = _count(completed.stdout)
        if completed.returncode != 0 or count is None:
            msg = (
                f"The cores of {self.machine.name} couldn't be counted: "
                f"{decode_output(completed.stderr)}"
            )
            raise ProviderError(msg)
        return count

    @override
    def free_cores(self) -> CoreCount:
        """Return the machine's cores that runs may use, and those that no run of the user holds.

        One command reads the bookings on the machine, and books nothing. Raise
        ``BookingError`` when they can't be read.
        """
        # it can wait for the lock behind a run's start, which can take the timeout itself
        return count_cores(self.transport, machine_cores(self.machine), timeout=2 * self.timeout)

    @override
    def script(self, attempt: Attempt) -> str:
        """Return the ``run.sh`` that ``send`` writes for ``attempt``; nothing runs on the machine.

        Raise ``RequestRefusedError`` or ``UnsupportedResourcesError`` as ``check`` does.
        """
        self.check(attempt.request)
        environment = environment_of(self.machine, attempt.request.environment)
        request_file = RequestFile(attempt=attempt, computer=self.computer)
        return run_script(
            request_file, environment, self.machine.tmpdir, memory_cgroup=self.machine.memory_cgroup
        )

    @override
    def launch(self, attempt: Attempt) -> RunRef:
        """Book the run's cores, start ``run.sh`` detached, and wait until it writes ``pid``.

        One command does it all, under the bookings' lock, and goes on when this computer sleeps
        or loses its connection: another booking waits for the run's start. Call it again
        for a run that waits for its cores. Raise ``WaitingForCoresError`` when the cores aren't
        free, ``BookingError`` when they can't be booked, and ``ProviderError`` when ``run.sh``
        didn't start in time; the folder is then kept, as ``run.sh`` may still start. It raises
        ``ProviderError`` too when ``run.sh`` ended without its ``pid``, such as on a full disk or
        without ``setsid``: the command never starts, and the run waits to be launched again,
        without its cores. A ``run.sh`` that version 0.1.0 sent can have run the command: this run
        can't be launched again.

        The run folder keeps why the launch failed, unless ``run.sh`` may still start: ``states``
        gives it as the ``reason`` of a run that waits, on every computer.
        """
        folder = attempt.folder
        ref = RunRef(machine=self.machine.name, folder=folder)
        try:
            booking = book_cores(
                self.transport,
                folder,
                cores_wanted(attempt.request.resources),
                machine_cores(self.machine),
                computer=self.computer,
                # the booking, which can wait for another run's start, then this run's start
                timeout=3 * self.timeout,
                then=["sh", "-c", _LAUNCH, "sh", str(folder), str(tenths(self.timeout))],
                allowed=attempt.request.resources.allowed_cores,
            )
        except NotStartedError as error:
            msg = f"The run in {folder} didn't start: {error}"
            raise ProviderError(msg) from error
        if isinstance(booking, NoFreeCores):
            raise WaitingForCoresError(ref, booking.free)
        return ref

    @override
    def _make_workspace(self, request: RunRequest) -> None:
        """Make the workspace if it is missing; refuse a request that the machine hasn't cores for.

        A machine with a core list has refused it already.
        """
        workspace = self.machine.workspace
        completed = self.transport.run(
            ["sh", "-c", _WORKSPACE, "sh", str(workspace)], timeout=self.timeout
        )
        try:
            cores = parse_cores(decode_output(completed.stdout))
        except CoreListError:
            cores = ()
        if completed.returncode != 0 or not cores:
            msg = f"The workspace {workspace} couldn't be made: {decode_output(completed.stderr)}"
            raise ProviderError(msg)
        if machine_cores(self.machine) is ALL_CORES:
            check_cores(self.machine, request, cores)

    @override
    def observe(self, refs: Sequence[RunRef]) -> dict[RunRef, ObservedRun]:
        """Return the state of each run as ``states`` does, with the computer that holds it.

        One command reads both. A run that another computer took over names that computer. One
        that another app of this computer took over says so (``other_app``).
        """
        # the time before the command: an observation that crosses a cancel is the older one
        observed_at = self._clock()
        completed = self.transport.run(
            ["sh", "-c", _STATES, "sh", *(str(ref.folder) for ref in refs)],
            timeout=self.timeout,
        )
        if completed.returncode != 0:
            # the script itself ends with 0: a failure leaves every run's state unknown
            msg = f"The states of the runs couldn't be read: {decode_output(completed.stderr)}"
            raise ProviderError(msg)
        runs: dict[RunRef, ObservedRun] = {}
        # not splitlines, which cuts at the other line ends that a text of the machine can hold
        for line in filter(None, completed.stdout.decode(errors="replace").split("\n")):
            parsed = _parse_line(self, line, refs, observed_at)
            if parsed is None:
                _LOGGER.warning("Skipped a line of the run states: %r", line)
            else:
                runs[parsed[0]] = parsed[1]
        return runs

    @override
    def cancel(self, ref: RunRef) -> None:
        """Stop the run: ``TERM``, then ``KILL`` after the grace. Return once it has ended.

        When ``run.sh``, or ``watch.py`` without it, is killed before it passes ``TERM`` on, the
        cancel sends ``TERM`` again. The grace counts from the ``TERM`` that the command got.

        A run that has ended, whose session is gone, or whose folder is gone, stays as it is.
        Before ``run.sh`` has written its ``pid``, the cancel is only marked: the run is then
        ``canceled``, and ``run.sh``, if it starts, ends before the command starts. Raise
        ``RunTakenOverError`` when another computer, or another app of this one, took the run over:
        the run is left as it is, take it over to cancel it. A run that no computer holds can be
        canceled.
        """
        grace = tenths(self.cancel_grace)
        self._cancel(
            ref,
            [
                "sh",
                "-c",
                _CANCEL,
                "sh",
                str(ref.folder),
                str(grace),
                str(tenths(_AFTER_KILL_S)),
                self.computer,
                self.app or "",
            ],
            # the longest: what holds TERM is killed at the end of the first grace, after
            # term_sending, whose doubt has a grace, then TERM its own. Or run.sh has the doubt
            timeout=self.timeout
            + 3 * self.cancel_grace
            + max(self.cancel_grace, _DOUBT_OF_RUN_SH_S)
            + _AFTER_KILL_S,
        )

    @override
    def follow_log(self, ref: RunRef, offset: int = 0) -> tuple[str, ...]:
        """Return the argv that streams the run's log from byte ``offset`` until the run ends."""
        if offset < 0:
            msg = f"A log offset counts bytes from 0, not {offset}"
            raise ValueError(msg)
        return self.transport.stream(["sh", "-c", _FOLLOW, "sh", str(ref.folder), str(offset + 1)])


def _locked(provider: RunFolderProvider, ref: RunRef) -> tuple[str, ...]:
    """Return the argv prefix that runs a command under the run folder's lock."""
    return ("sh", "-c", _LOCKED, "sh", str(ref.folder), f"{provider.timeout:g}")


def run_locked(
    provider: RunFolderProvider,
    ref: RunRef,
    command: Sequence[str],
    *,
    timeout: Optional[float] = None,
) -> Completed:
    """Run ``command`` under the run folder's lock; raise the lock's errors.

    ``timeout`` counts the wait for the lock: twice the provider's by default.
    """
    completed = provider.transport.run(
        [*_locked(provider, ref), *command],
        timeout=2 * provider.timeout if timeout is None else timeout,
    )
    error = _lock_error(ref, completed.returncode)
    if error is not None:
        raise error
    return completed


def _lock_error(ref: RunRef, returncode: int) -> Optional[ProviderError]:
    if returncode == _BUSY:
        return RunBusyError(ref)
    if returncode == _GONE:
        return RemoteCopyGoneError(ref)
    return None


def is_other_app(provider: RunFolderProvider, holder: Optional[str], taken_over: str) -> bool:
    """Return whether another app of this computer holds the run, as ``OTHER_APP`` does."""
    return held_by_other_app(provider.computer, provider.app, holder, taken_over)


def _taken_error(
    provider: RunFolderProvider, ref: RunRef, returncode: Optional[int], holder: str
) -> Optional[RunTakenOverError]:
    """Return the error of a command that a run held elsewhere refused, or ``None``."""
    if returncode == _HELD_ELSEWHERE:
        return RunTakenOverError(ref, holder.strip())
    if returncode == _HELD_BY_APP:
        return RunTakenOverError(ref, provider.computer, other_app=True)
    return None


def _remove(provider: RunFolderProvider, ref: RunRef, *, launched: bool = True) -> None:
    """Remove the run folder, as ``remove`` says; a run launched, if ``launched``."""
    folder = ref.folder
    which = "any" if launched else "never-launched"
    try:
        removed = run_locked(
            provider,
            ref,
            [
                *("sh", "-c", _REMOVE, "sh", str(folder)),
                *(provider.computer, which, provider.app or "", provider.over_script),
            ],
        )
    except RemoteCopyGoneError:
        return
    taken = _taken_error(provider, ref, removed.returncode, decode_output(removed.stderr))
    if taken is not None:
        raise taken
    if removed.returncode == _NOT_THIS_FORMAT:
        msg = (
            f"The folder {folder} is left as it is: its request.json is missing, or not in "
            f"format {FORMATS}, so nothing proves that ComposeUI HPC made it."
        )
        raise UnreadableError(msg)
    if removed.returncode == _LAUNCHED:
        msg = f"The run in {folder} was launched or taken over: take it over to follow it here."
        raise KeptRunError(msg)
    if removed.returncode == _GOES_ON:
        msg = f"The run in {folder} goes on: cancel it first, then remove it."
        raise ProviderError(msg)
    if removed.returncode != 0:
        msg = f"The run in {folder} couldn't be removed: {decode_output(removed.stderr)}"
        raise ProviderError(msg)


def tenths(seconds: float) -> int:
    """Return ``seconds`` in tenths, 1 at least: the unit of the scripts' waits."""
    return max(1, round(seconds * _TENTHS))


def _stored_run(
    provider: RunFolderProvider, workspace: PurePosixPath, fields: Sequence[bytes]
) -> Union[StoredRun, UnreadableFolder]:
    """Read one run folder of the listing: its name, then its files, each ``-`` or ``+text``."""
    name, request, holder, retrieved, taken_over = fields
    ref = RunRef(machine=provider.machine.name, folder=workspace / os.fsdecode(name))
    retrievals, retrieved_problem = read_retrievals(retrieved)
    request_file = read_request(request)
    if isinstance(request_file, UnreadableError):
        return UnreadableFolder(
            ref=ref, problem=request_file, holder=read_holder(holder), retrieved=retrievals
        )
    return StoredRun(
        ref=ref,
        attempt=request_file.attempt,
        computer=request_file.computer,
        holder=read_holder(holder),
        retrieved=retrievals,
        problem=retrieved_problem,
        other_app=held_by_other_app(
            provider.computer, provider.app, read_holder(holder), read_holder(taken_over) or ""
        ),
    )


# a line of the states command; a file's spaces around its value are left out
_LINE = re.compile(
    r"(?P<index>[0-9]+)\t(?:(?P<missing>missing)|folder"
    r"\t *(?P<state>-|slurm|" + "|".join(state.value for state in FolderState) + r") *"
    r"\t *(?P<exit_code>-|[0-9]+) *"
    r"\t(?P<cancel_requested>[01])\t(?P<canceled>[01])\t(?P<out_of_memory>[01])"
    r"\t(?P<time_limit_reached>[01])\t(?P<started>[01])\t(?P<alive>[01])"
    # any text: cores that can't be read don't hide the run's state
    r"\t(?P<launched>[01])\t(?P<cores>[^\t]*)\t(?P<memory_cap>[^\t]*)\t(?P<holder>[^\t]*)"
    r"\t(?P<taken_over>[^\t]*)"
    r"\t(?P<why>[^\t]*))"
)


def _count(output: bytes) -> Optional[int]:
    """Return the count that ``nproc`` printed, or ``None`` for another output."""
    text = decode_output(output).strip()
    return int(text) if text.isdigit() else None


def _parse_line(
    provider: RunFolderProvider, line: str, refs: Sequence[RunRef], observed_at: datetime
) -> Optional[tuple[RunRef, ObservedRun]]:
    """Read one line of the states command, or return ``None`` when it doesn't parse."""
    match = _LINE.fullmatch(line)
    if match is None or int(match["index"]) >= len(refs):
        return None
    ref = refs[int(match["index"])]
    if match["missing"]:
        return ref, ObservedRun(RunState(ExecutionState.unknown, observed_at, reason=GONE_REASON))
    holder = match["holder"].strip() or None
    other_app = is_other_app(provider, holder, match["taken_over"].strip())
    if match["state"] == "slurm":
        state = RunState(ExecutionState.unknown, observed_at, reason=OTHER_KIND)
        return ref, ObservedRun(state, holder, other_app)
    folder = FolderFiles(
        state=None if match["state"] == "-" else FolderState(match["state"]),
        exit_code=None if match["exit_code"] == "-" else int(match["exit_code"]),
        cancel_requested=match["cancel_requested"] == "1",
        canceled=match["canceled"] == "1",
        out_of_memory=match["out_of_memory"] == "1",
        time_limit_reached=match["time_limit_reached"] == "1",
        started=match["started"] == "1",
        alive=match["alive"] == "1",
        launched=match["launched"] == "1",
    )
    cores = read_cores(match["cores"]) if folder.launched else None
    state = attrs.evolve(
        folder_state(folder, observed_at),
        cores=cores,
        memory_cap=read_memory_cap(match["memory_cap"]),
    )
    if state.execution is ExecutionState.waiting_for_cores:
        state = attrs.evolve(state, reason=match["why"].rstrip(" \ufffd") or None)
    return ref, ObservedRun(state, holder, other_app)
