# Send and retrieve

A run's inputs go from your computer to the run folder, and its results come back. This page
shows how to list the inputs, send them, list the results, and retrieve them safely. The
functions are in `composeui_hpc.runner.transfers`; the retrieval is the provider's `retrieve`.

## List the inputs

`build_file_list` lists the files to send: the input folder, minus the exclusions, plus the
external inputs.

```python
from pathlib import Path, PurePosixPath

import composeui_hpc as hpc

inputs = hpc.build_file_list(
    Path("/home/user/studies/plate"),
    exclusions=("results/*", "*.vtu"),
    external_inputs=(Path("/data/meshes/plate.med"),),
)
print(inputs.total, "bytes")
for file in inputs.biggest(5):
    print(file.size, file.name)
```

- **The input folder's files go to `inputs/`**, and the external inputs to `external/`, by
  name. An external folder keeps its tree.
- **The next external inputs of one name go beside it:** the second `base` to
  `external.2/base`, the third to `external.3/base`, in the order of the request. One path
  given twice, written the same way, is one input. An external input whose path ends with
  `..` or `/` is refused. Ask `machine_path` where each one is, rather than writing the place
  yourself.
- **The default exclusions always apply** (`DEFAULT_EXCLUSIONS`): `.git`, `__pycache__`,
  `*.pyc`, `.*.swp`, `*~`, `.#*` and `.DS_Store`.
- **A pattern without `/` matches a name at any depth**, such as `__pycache__` or `*.pyc`. A
  pattern with `/` matches the path from the input folder, such as `results/*` or `mesh/old`.
  The files of an excluded folder are excluded with it.
- **Links.** A link that leads inside its folder is sent as the file it leads to. A link out of
  the folder, a broken link and a missing input are refused, all of them at once, in an
  `InputsError`. Its `problems` names each input.
- **Sockets, pipes and devices are skipped.**

**Send only the paths that the run reads.** An app that knows its inputs, such as from the
case file that names them, gives their paths relative to the input folder:

```python
inputs = hpc.build_file_list(
    Path("/home/user/studies/plate"),
    exclusions=("results/*",),
    paths=hpc.InputPaths((PurePosixPath("plate.comm"), PurePosixPath("meshes"))),
)
```

- **Each path goes to the same place under `inputs/`:** `meshes/plate.med` to
  `inputs/meshes/plate.med`. A named folder keeps its tree, and the exclusions match from the
  input folder, as in a whole folder. A link inside it to a folder that holds it is skipped, as
  in a whole folder.
- **The rest of the input folder isn't read.** A broken link or a link out of the folder
  elsewhere in it refuses nothing. A big study sends only its inputs.
- **A named path is refused** when it is missing, a broken link, out of the folder through a
  link on its way, or left out by an exclusion, itself or through a folder that holds it. A
  named folder whose files are all excluded, or that holds none, is refused too. Send such a
  folder, as an earlier run's results, as an external input.
- **No path, `()`, sends nothing of the input folder:** only the external inputs.
- **In a request,** give them as `input_paths=hpc.InputPaths((PurePosixPath("plate.comm"),))`.
  `InputPaths` refuses an absolute path, a path with `..`, and a path with `\` or `:`, such as
  `D:/x` from Windows. `jobs.run` and `machine_path` then list these paths alone. A request
  with `input_paths` is written in `request.json`'s format 2, which an older version refuses.
- **On Windows, write a path with the case of the disk.** It is sent with the case that the
  app writes, and the exclusions compare it as written: `RESULTS/run-1` isn't left out by
  `results/*`.

The `FileList` gives what the app's size dialog needs: `total`, the size of all the files, and
`biggest(count)`, the biggest files first. Above the machine's `send_confirm_mb`, the app shows
them and asks before it sends.

## Send the inputs

`PlainProvider.start` sends the `FileList` that it gets:

```python
ref = provider.start(attempt, inputs=inputs, progress=show_bytes_sent)
```

- **The free space is checked first.** With less free space in the workspace than
  `inputs.total`, `start` raises `NotEnoughSpaceError` before anything is made. The message
  gives both sizes: "Not enough space in /scratch/user/my-app: 12.0 GB needed, 3.1 GB free."
- **One tar stream** goes through the transport. `progress` gets the bytes sent so far.
- **A send that fails removes the run folder**, so that a retry starts again from the start.
  The retries are the app's: the design plans up to 3, with a growing delay
  ([ROADMAP §11](../../ROADMAP.md#11-sending-and-retrieving)).

## Keep the inputs as they are at Run

A send can start later than the user's click on Run: the app layer sends one big list at a time
per machine. The user can change a file meanwhile, such as for the next run. Keep the list as it
is at the click:

```python
inputs = inputs.holding([Path("/home/user/studies/plate/plate.comm")]).dated()
```

- **`holding(paths)` reads the content of these files now.** They are sent as they are now, at
  the same place, with the same date, also once they are changed or removed. Hold the small
  files that the user edits, such as a case file: the content stays in memory until the send.
  Each path is that of one file of the list. `holding` raises `InputsError` for a folder, for a
  file that isn't in the list, and for a file that can't be read. Write the path as the list
  does: a path through another link isn't found.
- **`machine_path` finds a held file while it stays on your computer.** It reads the folder again:
  once the file is removed, it has no path. Ask for the path before, or keep the file.
- **`dated()` keeps the size and the date of the others,** such as the meshes. If one changes or is
  removed before the end of its send, the send fails with `InputChangedError`, and the run
  folder is removed. A change that keeps both the size and the date isn't seen.
- **`jobs.run` and `jobs.retry` call `dated()`** as their job starts: a change before that is
  sent. To refuse a change made while a dialog shows the list, call `dated()` before the dialog: the
  first date stays. Call `holding` yourself: only the app knows which files are small and edited.
- **Without them,** each file is sent as it is when the send reads it.

## Write the app's files

Some solvers read a case file that names their inputs, such as code_aster's export. Its
content depends on the run: the paths of the inputs on the machine, the resources. Write it for
each attempt, and give it to `send` or `start` as `files`:

```python
import json

attempt = provider.new_attempt(request)
mesh = hpc.machine_path(attempt, Path("/home/user/studies/plate/mesh.med"))
case = {"mesh": str(mesh), "threads": attempt.request.resources.threads}
ref = provider.start(
    attempt,
    inputs=hpc.build_file_list(Path(request.input_folder), request.exclusions),
    files={"case.json": json.dumps(case).encode()},
)
```

- **The files go to the run's working folder**, `attempt.working_folder`: the folder where the
  command starts, beside its log. So the command names them by a relative path:
  `hpc.Command("solver", ("case.json",))`. A path may hold folders, such as
  `settings/mesh.txt`.
- **Each file is bytes.** Encode a text with the encoding that the solver reads.
- **A path that would leave the working folder is refused** with a `ValueError`, before
  anything runs on the machine: an empty or absolute path, a path with `..`, a backslash or a
  NUL, `log` (the command's log) or a path under it, two names of one path, and a file that is
  the folder of another, such as `a` and `a/b`.
- **They are written with the run folder**, for the account only, and sent again from the
  start after a failed send, as the inputs are.
- **They come back with the results,** as every file of the working folder: you find the case
  file of each run beside its log.

## Find an input on the machine

`machine_path(attempt, local_path)` gives the path on the machine of a file or a folder of the
inputs, once the attempt is sent:

| On your computer | On the machine |
| --- | --- |
| `<input folder>/mesh/part.med` | `<run folder>/inputs/mesh/part.med` |
| `<external input>`, a file | `<run folder>/external/<its name>` |
| `<external input>/a.txt`, in a folder | `<run folder>/external/<folder's name>/a.txt` |
| The second external input of a name | `<run folder>/external.2/<its name>` |

It reads the request of the attempt: its input folder, exclusions and external inputs. Write
its paths into the app's files, rather than `inputs/` yourself: the rule is the library's.

**It returns `None` for a path that the send leaves out:** outside the input folder and the
external inputs, missing, excluded, a folder that holds no file sent, or a folder above the
inputs. So a missing input shows before the run, not when the solver can't open it.

**It reads the request, not the list that you send.** Its paths are the paths that the send
makes when the send gets the request's own list, as `build_file_list` gives it. A file that you
take out of this list alone, such as in a size dialog, still has a path: put it in the
request's `exclusions` instead.

For example, `jobs.run` of the app layer leaves the folder of the results out of each run.
A file of an earlier run's results has no path on the machine: take it from the earlier run on
the machine (see [Take a file from an earlier run](#take-a-file-from-an-earlier-run)), or send
it again as one of the request's `external_inputs`.

**Write the path as the request writes its inputs.** A link is sent under its own name, so a
path through another link to the same folder has no path on the machine. A folder sent twice,
in the input folder and as an external input, is found where its files are: in `external/`,
or `external.<n>/`.

`machine_path` lists the inputs as `build_file_list` does, and raises `InputsError` in the
same cases. Call it once per path, not once per file of a large folder. With `input_paths`, it
reads only the named paths, not the whole input folder.

## Take a file from an earlier run

A run that continues an earlier one needs a file that the earlier run wrote, such as a database
or the last time step. When the earlier run is on the same machine, the machine copies the file
from one run folder to the other. Nothing goes through the network, either way.

```python
import composeui_hpc as hpc
from pathlib import PurePosixPath

base = hpc.EarlierInput(earlier.folder, PurePosixPath("results/base"))
request = hpc.RunRequest(
    machine="server",
    environment="stable",
    command=hpc.Command("python3", ("../inputs/solver.py",)),
    input_folder=hpc.LocalPath("/home/user/studies/plate"),
    earlier_inputs=(base,),
)
attempt = provider.new_attempt(request)
hpc.earlier_path(attempt, base)  # <run folder>/earlier/<earlier folder's name>/results/base
```

- **`EarlierInput(folder, path)`** names the earlier attempt by its run folder, as its `RunRef`
  gives it (`record.ref.folder` in the app layer), and the file or folder by its path in the
  earlier run's working folder, `run/`. The earlier run is on the request's machine. The path
  holds no `..`, `\` or `:`.
- **`earlier_path(attempt, earlier)`** gives its place in the new run:
  `earlier/<earlier run folder's name>/<path>`, such as `earlier/plate-20261213-142501-3f9a2c7e.2/`
  for a second attempt. Write it into the app's files. Two earlier run folders of one name are
  refused: their copies would share one place.
- **`earlier/` is outside `run/`:** a change that the new run makes to its copy isn't retrieved,
  and a later run can't take it from there. Write what a later run needs into `run/`.
- **It is a copy,** never a link: a solver that changes the file in place leaves the earlier
  run's results as they were. On btrfs or XFS, `cp --reflink=auto` makes the copy at once; on
  other file systems, it takes the time of a copy on the machine's disk. The machine needs a
  `cp` that knows `--reflink`, as GNU's does.
- **`run.sh` copies it, before the command starts.** The copy is detached, as the run is: it
  goes on when the app closes, and Cancel ends it. Its time is not counted in the time limit,
  and the run's cores are booked during it.
- **`provider.check_earlier(request)` checks before the send,** in one command: each earlier run
  is still there and has ended, and each path is there. No part of the path is a link, and no
  link in it is absolute or leads out of it: the copy keeps links as links, and would then
  share the earlier run's files. It raises `EarlierRunGoneError`, a `RemoteCopyGoneError`, for
  an earlier run that is gone, and `RequestRefusedError` with the reason for the others. `send`
  calls it, and adds the size of the copies to the free space it needs. `jobs.run` and
  `jobs.retry` call it before they record the run or the attempt. It walks the folder within
  the provider's `timeout`: a folder of very many files can pass it.
- **`run.sh` checks again before it copies.** An earlier run removed after the send makes the run
  `failed`, with the exit code `91` and the reason in the log. The command never starts.
- **A path inside another path of the same earlier run is refused:** it would be copied twice.
  The same path given twice is copied once.
- **The earlier run must still be on the machine.** By default, a run folder is removed once
  everything is retrieved (`remove_after_retrieval`). It stays when the earlier run's request
  has `keep_on_machine=True`, or while a file of it isn't retrieved, such as a big file left
  out of the choice of files. When it is gone, send the file again as an external input.
- **A retry copies again** from the earlier run. If the earlier run is gone by then, start a new
  run with the file as an external input.
- A request with `earlier_inputs` or `keep_on_machine` is written in `request.json`'s format 3,
  which an older version refuses.

## List the results

When the run has ended, `list_results` lists the files that the command wrote in `run/`, with
their sizes:

```python
import composeui_hpc as hpc

files = hpc.list_results(provider.transport, ref.folder, timeout=30)
total = sum(file.size for file in files)
```

Each `RemoteFile` has its `name`, relative to `run/`, and its `size`. The run's log, `log`, is
one of them. Above the machine's `retrieve_choose_mb`, the app lets the user choose the files to
retrieve. The others stay on the machine. `list_results` raises `OSError` when the files can't
be listed, such as when the run folder is gone.

The provider's `results` reads the same list, and also what the run folder says of it, in one
command:

```python
results = provider.results(ref)
results.files  # the RemoteFile values, as list_results gives them
results.holder  # the computer that holds the run
new = [f for f in results.files if f.name not in results.retrieved_by("laptop")]
```

`results.retrieved` holds each retrieval that the folder's `retrieved` file records.
`results.problem` says why that file couldn't be read, such as one written by a newer version:
`retrieved` is then empty. `results` raises `RemoteCopyGoneError` when the run folder is gone.

## Retrieve the results

The provider's `retrieve` gets the chosen files into a destination folder:

```python
from pathlib import Path

import composeui_hpc as hpc

try:
    provider.retrieve(ref, files, Path("/home/user/studies/plate"))
except hpc.RunTakenOverError as taken:
    ...  # taken.holder, another computer, took the run over: it retrieves the run
except hpc.DestinationMissingError:
    ...  # the folder was moved or deleted: ask the user where the results go
except hpc.PartlyRetrievedError as partly:
    ...  # partly.retrieved are in place; partly.missing stay on the machine
```

Only the computer that holds the run retrieves it: the one that started it, or the last one that
took it over (see [Take a run over](stored-runs.md#take-a-run-over)). On the machine, the
`tar` that reads the files runs under the run folder's lock, once the holder is checked. Then
the folder's `retrieved` file records the files and your computer.

`retrieve` never leaves a half-written folder:

1. It checks each name: relative, without `..`, and valid on your computer. On Windows,
   `a:b.txt`, `NUL` or `notes.` are refused: `name_problem` says why.
2. It checks the destination: it must exist, and no folder or file of it may take a result's
   place.
3. It checks the free space on your computer.
4. It unpacks the stream into `destination/.<folder>.partial/`, where `<folder>` is the name of
   the attempt's run folder, such as `<run-id>` or `<run-id>.2`. It checks each member before it
   writes it: a requested file, received once, a regular file or a link to a file received
   before. It unpacks with `tarfile`'s `filter="data"`.
5. It moves each file into place, over an older copy, and removes the partial folder.

Before the move, a failure removes the partial folder, and nothing in the destination changes.
A move can fail, such as on a file that another program holds open on Windows: the files moved
before it stay in place, and `PartlyRetrievedError` names both lists.

| Error | Meaning |
| --- | --- |
| `DestinationMissingError` | The destination folder no longer exists: the user chooses where the results go |
| `NotEnoughSpaceError` | Your computer lacks the space: "N GB needed, M GB free" |
| `UnsafeArchiveError` | A name or a member that isn't a requested file, such as a link out of the folder |
| `PartlyRetrievedError` | Some files are in place, the others couldn't be moved there |
| `RetrievalError` | The base of `DestinationMissingError`, `UnsafeArchiveError` and `PartlyRetrievedError`, not of `NotEnoughSpaceError`; alone, a result whose place is taken, or a Python that can't unpack safely |
| `RunTakenOverError` | Another computer holds the run, named in its `holder`: nothing was retrieved |
| `RunBusyError` | Another app retrieves the run, or takes it over, now: try again once it has ended |
| `RemoteCopyGoneError` | The run folder no longer exists, perhaps retrieved from another computer |

To retrieve results, the Python on your computer must be recent enough to unpack files safely
(`tarfile.data_filter`):

| Your Python | Version needed |
| --- | --- |
| 3.9 | 3.9.17 or a later 3.9 |
| 3.10 | 3.10.12 or a later 3.10 |
| 3.11 | 3.11.4 or a later 3.11 |
| 3.12 and newer | any |

With an older one, such as 3.10.6, `retrieve` raises `RetrievalError`: "Python 3.10.6 can't
unpack results safely. Use Python 3.9.17, 3.10.12, 3.11.4 or a later release of the same
series, or Python 3.12 or newer." There is no unsafe fallback.

A failed retrieval doesn't change the run's execution state: the run stays `completed`, and the
remote copy stays on the machine. Retry it, or retrieve into another folder.

`copy` gets the files of a run that goes on, as they are now, with the same checks. Its
destination must exist, as for `retrieve`:

```python
destination = Path("/home/user/studies/plate/results/copy-1")
destination.mkdir(parents=True, exist_ok=True)
provider.copy(ref, results.files, destination)
```

A copy isn't a retrieval: the folder's `retrieved` file doesn't change, and the run goes on. A
file that the run writes meanwhile can come incomplete. Only the computer that holds the run
copies it.

## The queue per machine

`next_transfers` orders one line of transfers, for a program of yours: one at a time per machine,
in the order given. Different machines transfer at the same time. Use one line for the sends and
another for the retrievals, as `RunJobs` does, so that a run doesn't wait for the results of
another. It gives the transfers to start now:

```python
import composeui_hpc as hpc

waiting = (
    hpc.QueuedTransfer("send run-a", machine="server", size=400_000_000),
    hpc.QueuedTransfer("send run-b", machine="server", size=300_000_000),
    hpc.QueuedTransfer("send run-c", machine="server-2", size=200_000_000),
)
hpc.next_transfers(waiting, running=())  # run-a and run-c: run-b waits for server
```

A transfer under 5 MB (`SMALL_TRANSFER_BYTES`) never waits, and never holds a machine.
