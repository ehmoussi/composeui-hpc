# Send and retrieve

A run's inputs go from your computer to the run folder, and its results come back. This page
shows how to list the inputs, send them, list the results, and retrieve them safely. The
functions are in `composeui_hpc.runner.transfers`.

## List the inputs

`build_file_list` lists the files to send: the input folder, minus the exclusions, plus the
external inputs.

```python
from pathlib import Path

from composeui_hpc.runner.transfers import build_file_list

inputs = build_file_list(
    Path("/home/user/studies/plate"),
    exclusions=("results/*", "*.vtu"),
    external_inputs=(Path("/data/meshes/plate.med"),),
)
print(inputs.total, "bytes")
for file in inputs.biggest(5):
    print(file.size, file.name)
```

- **The input folder's files go to `inputs/`**, and the external inputs to `external/`, by
  name. An external folder keeps its tree. Two external inputs with the same name are refused.
- **The default exclusions always apply** (`DEFAULT_EXCLUSIONS`): `.git`, `__pycache__`,
  `*.pyc`, `.*.swp`, `*~`, `.#*` and `.DS_Store`.
- **A pattern without `/` matches a name at any depth**, such as `__pycache__` or `*.pyc`. A
  pattern with `/` matches the path from the input folder, such as `results/*` or `mesh/old`.
  The files of an excluded folder are excluded with it.
- **Links.** A link that leads inside its folder is sent as the file it leads to. A link out of
  the folder, a broken link and a missing input are refused, all of them at once, in an
  `InputsError`. Its `problems` names each input.
- **Sockets, pipes and devices are skipped.**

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

## List the results

When the run has ended, `list_results` lists the files that the command wrote in `run/`, with
their sizes:

```python
from composeui_hpc.runner.transfers import list_results

files = list_results(provider.transport, ref.folder, timeout=30)
total = sum(file.size for file in files)
```

Each `RemoteFile` has its `name`, relative to `run/`, and its `size`. The run's log, `log`, is
one of them. Above the machine's `retrieve_choose_mb`, the app lets the user choose the files to
retrieve. The others stay on the machine. `list_results` raises `OSError` when the files can't
be listed, such as when the run folder is gone.

## Retrieve the results

`retrieve` gets the chosen files into a destination folder:

```python
from pathlib import Path

from composeui_hpc.runner.transfers import (
    DestinationMissingError,
    PartlyRetrievedError,
    retrieve,
)

try:
    retrieve(provider.transport, ref.folder, files, Path("/home/user/studies/plate"), run_id)
except DestinationMissingError:
    ...  # the folder was moved or deleted: ask the user where the results go
except PartlyRetrievedError as partly:
    ...  # partly.retrieved are in place; partly.missing stay on the machine
```

`retrieve` never leaves a half-written folder:

1. It checks each name: relative, without `..`, and valid on your computer. On Windows,
   `a:b.txt`, `NUL` or `notes.` are refused: `name_problem` says why.
2. It checks the destination: it must exist, and no folder or file of it may take a result's
   place.
3. It checks the free space on your computer.
4. It unpacks the stream into `destination/.<run-id>.partial/`. It checks each member before it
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
| `RetrievalError` | The base of the errors above; alone, a result whose place is taken, or a Python that can't unpack safely |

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

## The queue per machine

One transfer at a time per machine, in the order of the runs. Different machines transfer at
the same time. `next_transfers` gives the transfers to start now:

```python
from composeui_hpc.runner.transfers import QueuedTransfer, next_transfers

waiting = (
    QueuedTransfer("send run-a", machine="server", size=400_000_000),
    QueuedTransfer("send run-b", machine="server", size=300_000_000),
    QueuedTransfer("send run-c", machine="server-2", size=200_000_000),
)
next_transfers(waiting, running=())  # run-a and run-c: run-b waits for server
```

A transfer under 5 MB (`SMALL_TRANSFER_BYTES`) never waits, and never holds a machine.
