# Send and retrieve

A run's inputs go from your computer to the run folder on the machine, and its results come
back. This page shows how to list the inputs, send them, list the results, and retrieve them
safely. `import composeui_hpc as hpc` gives the functions of this page. The retrieval is the
provider's `retrieve`.

In a ComposeUI app, `RunJobs` of the app layer makes these calls for you: see
[In a ComposeUI app](app.md). This page shows what happens under it, and what a script does
without it.

## What the examples use

The examples of this page start from a machine, its provider, a request and its first attempt.
[Machines and environments](machines.md) and [Start a run](runs.md#start-a-run) explain each of
them. Each example continues this one:

```python
from pathlib import Path, PurePosixPath

import composeui_hpc as hpc

server = hpc.Machine(
    name="server",
    kind=hpc.SSH(address="user@server.example.org", cores=hpc.ALL_CORES),
    workspace=PurePosixPath("/scratch/user/my-app"),
    tmpdir=PurePosixPath("/tmp"),
    environments=(hpc.Environment(name="stable", path=PurePosixPath("/opt/solver/1.0")),),
)
provider = hpc.PlainProvider(server, hpc.transport_for(server))
request = hpc.RunRequest(
    machine="server",
    environment="stable",
    command=hpc.Command("python3", ("../inputs/solver.py", "../inputs/case.json")),
    input_folder=hpc.LocalPath("/home/user/studies/plate"),
    exclusions=("results/*",),
)
attempt = provider.new_attempt(request)
show_bytes_sent = print  # gets the bytes sent so far
```

The study folder `/home/user/studies/plate` holds the fake solver of `examples/`, `solver.py`,
its case file `case.json`, and a folder `meshes/`. Once the run has started, `ref` is the
`RunRef` that `provider.start` returns: see [Send the inputs](#send-the-inputs).

## List the inputs

`build_file_list` lists the files to send: the input folder, minus the exclusions, plus the
external inputs.

```python
listed = hpc.build_file_list(
    Path("/home/user/studies/plate"),
    exclusions=("results/*", "*.vtu"),
    external_inputs=(Path("/data/meshes/plate.mesh"),),
)
print(listed.total, "bytes")
for file in listed.biggest(5):
    print(file.size, file.name)
```

- **The input folder's files go to `inputs/`**, and the external inputs to `external/`, by
  name. An external folder keeps its tree.
- **The next external inputs of one name go beside it:** the second `base` to
  `external.2/base`, the third to `external.3/base`, in the order of the request. One path
  given twice, written the same way, is one input. Ask `machine_path` where each one is, rather
  than writing the place yourself.
- **An external input needs a name of its own.** A path such as `a/..`, `.` or `/` has none,
  and is refused. `/data/meshes/` is the folder `meshes`.
- **The default exclusions always apply:** `.git`, `__pycache__`, `*.pyc`, `.*.swp`, `*~`,
  `.#*` and `.DS_Store`.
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
named = hpc.build_file_list(
    Path("/home/user/studies/plate"),
    exclusions=("results/*",),
    paths=hpc.InputPaths((PurePosixPath("solver.py"), PurePosixPath("meshes"))),
)
```

- **Each path goes to the same place under `inputs/`:** `meshes/plate.mesh` to
  `inputs/meshes/plate.mesh`. A named folder keeps its tree, and the exclusions match from the
  input folder, as in a whole folder. A link inside it to a folder that holds it is skipped, as
  in a whole folder.
- **The rest of the input folder isn't read.** So a broken link elsewhere in the folder refuses
  nothing, and neither does a link out of the folder. A big study sends only its inputs.
- **A named path is refused** when it is missing, a broken link, out of the folder through a
  link on its way, or left out by an exclusion, itself or through a folder that holds it. A
  named folder whose files are all excluded, or that holds none, is refused too. Send such a
  folder, as an earlier run's results, as an external input.
- **An empty `InputPaths(())` sends only the external inputs.** Nothing of the input folder
  goes.
- **In a request,** give them as `input_paths=hpc.InputPaths((PurePosixPath("solver.py"),))`.
  `InputPaths` refuses an absolute path, a path with `..`, and a path with `\` or `:`, such as
  `D:/x` from Windows. `machine_path` then lists these paths alone, and so does `jobs.run` of
  the app layer: `jobs` is a `RunJobs`, which drives the runs of a ComposeUI app (see
  [In a ComposeUI app](app.md)). A request with `input_paths` is written in `request.json`'s
  format 2 or newer, which an older version refuses.
- **On Windows, write a path with the case of the disk.** It is sent with the case that the
  app writes, and the exclusions compare it as written: `RESULTS/run-1` isn't left out by
  `results/*`.

The `FileList` gives what a size dialog needs: `total`, the size of all the files, and
`biggest(count)`, the biggest files first. Above the machine's `send_confirm_mb`, 2048 MB by
default, an app asks before it sends. In the app layer, `confirms_send(machine, files)` of
`composeui_hpc.app.views` says when, and `SendDialog` asks. A script decides alone.

## Send the inputs

`PlainProvider.start` sends the `FileList` that it gets, then starts the run. Build the list that
is sent from the request's own fields, so that its exclusions, external inputs and `input_paths`
apply:

```python
inputs = hpc.build_file_list(
    Path(request.input_folder),
    request.exclusions,
    [Path(path) for path in request.external_inputs],
    request.input_paths,
)
ref = provider.start(attempt, inputs=inputs, progress=show_bytes_sent)
```

- **The free space is checked before the run folder is made.** `start` makes the workspace
  first, if it is missing. With less free space there than the inputs need, plus the copies
  from earlier runs (see [Take a file from an earlier run](#take-a-file-from-an-earlier-run)),
  [the inputs that the machine keeps](#send-a-big-input-once) go first. If that isn't enough, it
  raises `NotEnoughSpaceError`. The message gives both sizes: "Not enough space in
  /scratch/user/my-app: 12.0 GB needed, 3.1 GB free."
- **One tar stream** goes through the transport. `progress` gets the bytes sent so far, with
  those that [the machine already had](#send-a-big-input-once).
- **A send that fails removes the run folder**, so that a new try starts again from the start. It
  keeps the folder when a computer [took the run over](stored-runs.md#take-a-run-over) meanwhile.
  This can be your own computer, from another session. With the runner layer alone, call `start`
  again. `RunJobs` of the app layer tries a send that the connection drops again, up to 3 times:
  first after 2 s, then each time twice as long. It doesn't try again a send that began more than a
  day ago.

## Send a big input once

You often run a study again with the same mesh and another case file. An SSH machine or a SLURM
cluster keeps each input of 1 MB or more that you send. The next run that needs the same content
gets a copy of it on the machine, and only the other files are sent. You have nothing to do.

- **The content decides,** not the name: a file that you renamed, or that another study uses, isn't
  sent again. A file that changed is sent.
- **Each run has its own copy.** A solver can write in its input: the other runs don't see it.
- **The machine checks each copy.** It never gives a damaged one: the file is sent.
- **The copies are in the hidden folder `.inputs` of the workspace,** readable by your account only.
  They stay after you remove a run. `stored_sizes` counts them in `total`.
- **`keep_inputs_gb` of the machine limits them,** to 10 GB by default. The oldest go first, and an
  input that no run used for 30 days goes too. An input bigger than the limit is sent each time. The
  copies never take more space than they leave free, and they go when a send lacks the space. The
  machine applies these limits during a send with an input of 1 MB or more, and a limit of 0 during
  any send of files.
- **With a quota on your account, set a low limit.** A machine shows the free space of its disk, not
  what is left of your quota. The copies can then take the space that the results of a run need, or
  its files from earlier runs.
- **To remove those of a study that you have finished,** click "Remove kept inputs…" in the Machines
  screen, and tick the study. See [Remove the inputs of a study](#remove-the-inputs-of-a-study).
- **To keep nothing on the machine,** such as for a client's data, set `keep_inputs_gb` to `0`. The
  next send removes the copies already there.
- **A send that is cut keeps nothing.** The next try sends again the files that the machine didn't
  have before.
- **The size dialog shows the size of all the inputs,** with those that the machine has: it opens
  before the machine is asked.

## Remove the inputs of a study

Keep the inputs while you run a study again and again, then remove them when it is finished. The
other studies keep theirs. In the Machines screen, click "Remove kept inputs…" and tick the study.
A script does the same:

```python
finished = Path("/home/user/studies/plate")
kept = provider.kept_inputs()
provider.remove_kept_inputs([study for study in kept if Path(study.folder) == finished])
```

- **A study is the input folder of its runs,** on the computer that sent them. `kept_inputs`
  returns a `KeptStudy` for each, the last used first, with its `folder`, its `computer`, its `size`
  and its `last_used`. A study that you moved is another study: the machine keeps its inputs under
  both folders until you remove the old one.
- **An input that two studies share is stored once,** and stays while one of them has it. The space
  that a removal frees can then be less than the size of the study. On a file system without hard
  links, only the first study has it: remove that study, and the next run of the other one sends it
  again.
- **Remove a study at any moment,** also during a run: each run has its own copy. The next run of
  the study sends its inputs again. During a send of the study, the machine can still keep the files
  that it receives after the removal.
- **`provider.remove_kept_inputs()` removes those of all the studies.**

## Keep the inputs as they are at Run

A send can start later than the user's click on Run: the app layer sends one big list at a time
per machine. The user can change a file meanwhile, such as for the next run. Keep the list as it
is at the click:

```python
inputs = inputs.holding([Path("/home/user/studies/plate/case.json")]).dated()
```

- **`holding(paths)` reads the content of these files now.** They are sent as they are now. The
  send writes them at the same place, with the same date, also when the user has changed or
  removed them since. Hold the small files that the user edits, such as a case file: the
  content stays in memory until the send. Each path is that of one file of the list. `holding`
  raises `InputsError` for a folder, for a file that isn't in the list, and for a file that
  can't be read. Write the path as the list does: a path through another link isn't found.
- **`machine_path` finds a held file while it stays on your computer.** It reads the folder
  again: once the file is removed, it has no path. Ask for the path before, or keep the file.
- **`dated()` keeps the size and the date of the others,** such as the meshes. If one changes
  or is removed before the end of its send, the send fails with `InputChangedError`, and the run
  folder is removed. A change that keeps both the size and the date isn't seen.
- **`jobs.run` and `jobs.retry` call `dated()`** as their job starts: a change before that is
  sent. To refuse a change made while a dialog shows the list, call `dated()` before the dialog:
  the first date stays. Call `holding` yourself: only the app knows which files are small and
  edited.
- **Without them,** each file is sent as it is when the send reads it.

## Write the app's files

Some solvers read a case file that names their inputs. Its content depends on the run: the
paths of the inputs on the machine, the resources. Write it for each attempt, and give it to
`send` or `start` as `files`. Here the case file of the fake solver gets the path of a mesh on
the machine, which a real solver would read. The request's command then reads `case.json` from
the working folder. This example makes a new run with that command:

```python
import json

import attrs

command = hpc.Command("python3", ("../inputs/solver.py", "case.json"))
request = attrs.evolve(request, command=command)
attempt = provider.new_attempt(request)
mesh = hpc.machine_path(attempt, Path("/home/user/studies/plate/meshes/plate.mesh"))
if mesh is None:
    raise ValueError("The mesh isn't sent: check the input folder and its exclusions.")
case = {"steps": 5, "mesh": str(mesh), "threads": attempt.request.resources.threads}
inputs = hpc.build_file_list(
    Path(request.input_folder),
    request.exclusions,
    [Path(path) for path in request.external_inputs],
    request.input_paths,
)
ref = provider.start(attempt, inputs=inputs, files={"case.json": json.dumps(case).encode()})
```

- **Build the list from the request's own fields,** as above. `machine_path` reads the request:
  a list that leaves out its external inputs or its `input_paths` doesn't send what
  `machine_path` finds.
- **The files go to the run's working folder**, `attempt.working_folder`: the folder where the
  command starts, beside its log. So the command names them by a relative path, such as
  `case.json`. A path may hold folders, such as `settings/mesh.txt`.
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
| `<input folder>/mesh/part.mesh` | `<run folder>/inputs/mesh/part.mesh` |
| `<external input>`, a file | `<run folder>/external/<its name>` |
| `<external input>/a.txt`, in a folder | `<run folder>/external/<folder's name>/a.txt` |
| The second external input of a name | `<run folder>/external.2/<its name>` |

It reads the request of the attempt: its input folder, exclusions and external inputs. Write
its paths into the app's files, rather than `inputs/` yourself: the rule is the library's.

**It returns `None` for a path that the send leaves out.** So a missing input shows before the
run, not when the solver can't open it. Such a path is one of these:

- outside the input folder and the external inputs;
- missing, or excluded;
- a folder that holds no file sent;
- a folder above the inputs.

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

## List the results

When the run has ended, `list_results` lists the files that the command wrote in `run/`, with
their sizes:

```python
files = hpc.list_results(provider.transport, ref.folder, timeout=30)
total = sum(file.size for file in files)
```

Each `RemoteFile` has its `name`, relative to `run/`, and its `size`. The run's log, `log`, is
one of them. Above the machine's `retrieve_choose_mb`, 2048 MB by default, an app lets the user
choose the files to retrieve: in the app layer, the run then waits in `waiting_for_choice`, and
`RetrieveDialog` asks. The others stay on the machine. `list_results` raises `OSError` when the
files can't be listed, such as when the run folder is gone.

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

- **`results.retrieved_by` says which files a computer retrieved,** not where, nor whether they are
  still there. Look into the destination folder before you remove the run from the machine.
- **`results.other_app` says whether another app on your computer took the run over:** `retrieve`
  then raises `RunTakenOverError`.

## Retrieve the results

The provider's `retrieve` gets the chosen files into a destination folder:

```python
destination = Path("/home/user/studies/plate/results") / attempt.run_id
destination.mkdir(parents=True, exist_ok=True)
try:
    provider.retrieve(ref, files, destination)
except hpc.RunTakenOverError as taken:
    ...  # taken.holder, another computer, took the run over: it retrieves the run
except hpc.DestinationMissingError:
    ...  # the folder was moved or deleted: ask the user where the results go
except hpc.PartlyRetrievedError as partly:
    ...  # partly.retrieved are in place; partly.missing stay on the machine
except hpc.TransportError:
    ...  # the connection dropped: retrieve again later
```

A folder per run keeps the results of one run apart from the inputs and from the other runs:
the app's files, such as `case.json`, come back with them.

Only the computer that holds the run retrieves it: the one that started it, or the last one that
took it over (see [Take a run over](stored-runs.md#take-a-run-over)). On the machine, the
`tar` that reads the files runs under the run folder's lock, once the holder is checked. Then
the folder's `retrieved` file records the files and your computer.

`retrieve` never leaves a half-written folder:

1. It checks each name: relative, without `..`, and valid on your computer. On Windows,
   `a:b.txt`, `NUL` or `notes.` are refused, and the error says why.
2. It checks the destination: it must exist, and no folder or file of it may take a result's
   place.
3. It checks the free space on your computer.
4. It unpacks the stream into `destination/.<folder>.partial/`, where `<folder>` is the name of
   the attempt's run folder, such as `<run-id>` or `<run-id>.2`. It checks each member before it
   writes it: a requested file, received once, a regular file or a hard link to a file received
   before. A symbolic link is refused. It unpacks with `tarfile`'s `filter="data"`.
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
| `RunTakenOverError` | Another computer holds the run, named in its `holder` (`""` when none does), or another app on your computer took it over (`other_app`). Take the run over to retrieve it. Nothing was retrieved |
| `RunBusyError` | Another app retrieves the run, or takes it over, now: try again once it has ended |
| `RemoteCopyGoneError` | The run folder no longer exists, perhaps retrieved from another computer |
| `OSError` | Your disk refused the files: they don't count as retrieved |
| `TransportError`, such as `ConnectionFailedError` or `TransferError` | The connection dropped, or the `tar` on the machine failed: retrieving again is safe |

**When the connection drops,** retrieving again is safe. During the stream, the partial folder is
removed, and nothing in the destination changes. After the move, only the record of the retrieval on
the machine is missing: the files are in place, and a new retrieval writes them again. `RunJobs` of
the app layer tries a retrieval again up to 3 times, after a dropped connection or a `RunBusyError`:
first after 2 s, then each time twice as long. With the runner layer alone, call `retrieve` again
later.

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

**A failed retrieval doesn't change the run's execution state,** such as `completed` or
`failed`, and the run folder stays on the machine. Retry it, or retrieve into another folder.
In the app layer, the run's transfer state says where the retrieval is, apart from its execution
state: `retrieving`, `retrieved`, `partly_retrieved`, `destination_missing` or `failed`, among
others. See [Core concepts](core-concepts.md) for the four states.

**The run folder stays on the machine after a retrieval,** with the runner layer alone:
`retrieve` never removes it. Remove it with the provider's `remove` (see
[Stored runs](stored-runs.md)). The app layer removes it once every file is retrieved and is still
on your computer, when the machine's `remove_after_retrieval` is on, as it is by default, unless the
request has `keep_on_machine=True`.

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

## Take a file from an earlier run

A run that continues an earlier one needs a file that the earlier run wrote, such as a database
or the last time step. When the earlier run is on the same machine, the machine copies the file
from one run folder to the other. Nothing goes through the network, either way.

Here `earlier` is the `RunRef` of the earlier run, as `provider.start` returned it, or
`record.ref` in the app layer:

```python
earlier = ref  # the run started above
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
  gives it, and the file or folder by its path in the earlier run's working folder, `run/`. The
  earlier run is on the request's machine. The path holds no `..`, `\` or `:`.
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
  `failed`, with the exit code `91` and the reason in the log. So does one removed during the copy,
  or just after it. The command never starts.
- **A path inside another path of the same earlier run is refused:** it would be copied twice.
  The same path given twice is copied once.
- **The earlier run must still be on the machine.** The app layer removes a run folder once
  everything is retrieved and is still on your computer, when the machine's
  `remove_after_retrieval` is on. The folder stays
  when the earlier run's request has `keep_on_machine=True`, or while a file of it isn't
  retrieved, such as a big file left out of the choice of files. When it is gone, send the file
  again as an external input.
- **A retry copies again** from the earlier run. If the earlier run is gone by then, start a new
  run with the file as an external input.
- A request with `earlier_inputs` or `keep_on_machine` is written in `request.json`'s format 3 or
  newer, which an older version refuses.

## Order the transfers per machine

`next_transfers` orders one line of transfers, for a program of yours: one at a time per machine,
in the order given. Different machines transfer at the same time. Keep one line for the sends and
another for the retrievals, so that a run doesn't wait for the results of another. `RunJobs`
follows the same rule. It gives the transfers to start now:

```python
waiting = (
    hpc.QueuedTransfer("send run-a", machine="server", size=400_000_000),
    hpc.QueuedTransfer("send run-b", machine="server", size=300_000_000),
    hpc.QueuedTransfer("send run-c", machine="server-2", size=200_000_000),
)
hpc.next_transfers(waiting, running=())  # run-a and run-c: run-b waits for server
```

- **`key`**, the first field of a `QueuedTransfer`, is any text that names the transfer for you.
- **`running`** holds the transfers in progress: their machines are busy.
- **A transfer under 5 MB never waits, and never holds a machine.**
