# ComposeUI HPC

Send long computations to a server, and get the results back later. A computation runs
detached, on a Linux server over SSH or on your computer: the program that started it can close,
and find the run again later.

ComposeUI HPC is made for [ComposeUI](https://github.com/ehmoussi/composeui) apps, but you don't
need ComposeUI to use it. Its runner layer depends only on `attrs` and `cattrs`: any Python app,
script or command line can use it. ComposeUI comes in only with the app layer: the run records,
the jobs that start, follow, cancel, retry and retrieve the runs, and the views of the runs and
the machines are built.

> **Status:** early. The runner layer is built and tested: machines, transports, Test
> connection, runs on a plain machine, sending and retrieving, core bookings, and the stored
> runs of a machine. On ComposeUI, the app layer records the runs, starts them, follows them,
> also after Open, cancels them, tries them again with other resources, and retrieves their
> results. It shows them in a table, a run's details and log as it comes, and its files; it
> asks before a big send or retrieval, and lets the user choose the machine and the resources.
> Its Machines screen edits the machines, tests them, and removes or takes over the runs stored
> on them. The reference app, `examples/app.py`, runs the fake solver through all of it, on
> your computer or over SSH. WSL, SLURM and the `composeui-hpc` command are planned.
> [The changelog](CHANGELOG.md) lists the changes that users see.
> The API can change in any release.

## Installation

ComposeUI HPC needs Python 3.9 or newer. It is not on PyPI yet: install it from GitHub,
or from a clone of the repository.

```bash
pip install "composeui-hpc @ git+https://github.com/ehmoussi/composeui-hpc.git"
pip install "composeui-hpc[ui] @ git+https://github.com/ehmoussi/composeui-hpc.git"
pip install .            # from a clone: the runner layer, attrs and cattrs only
pip install ".[ui]"      # from a clone, with ComposeUI, for the app layer
```

The `ui` extra installs ComposeUI from its `main` branch.

On the machine that runs the computations, ComposeUI HPC installs nothing. The machine needs
Linux, `sh` and these tools: `tar`, `taskset`, `timeout`, `setsid`, `nohup`, `flock`, `tail`,
`pgrep`, `pkill` and `python3`. To cap a run's memory, the machine also needs
`systemd-run --user`. When a run can't start, [Test connection](docs/user-guide/test-connection.md)
checks them.

To retrieve results, the Python on your computer must be recent enough to unpack files safely
(`tarfile.data_filter`):

| Your Python | Version needed |
| --- | --- |
| 3.9 | 3.9.17 or a later 3.9 |
| 3.10 | 3.10.12 or a later 3.10 |
| 3.11 | 3.11.4 or a later 3.11 |
| 3.12 and newer | any |

With an older one, such as 3.10.6, runs still work, but ComposeUI HPC refuses to retrieve
their results.

## Quickstart

[Getting started](docs/getting-started.md) runs a fake solver detached on your computer,
follows its log, and retrieves its results, in one short script. Then it runs the same solver
on a server over SSH.

## Documentation

The documentation site is at <https://ehmoussi.github.io/composeui-hpc/>. The CI builds it from
the `main` branch. Its pages are also in the repository:

- [The documentation's home page](docs/index.md): what ComposeUI HPC does and how it works.
- [Getting started](docs/getting-started.md): install, and a first run.
- [The user guide](docs/user-guide.md): machines, runs, transfers, Test connection.
- [The examples guide](docs/examples-guide.md): the reference app, the fake solver, and how to
  make it fail.
- [The technical guide](docs/technical-guide.md): the architecture, the tests and the checks.
- [The roadmap](ROADMAP.md): the design and the plan.

Build the documentation site with `make docs`, after `uv sync --group docs`. The site is in
`docs/_build/html`.

## License

ComposeUI HPC is under the MIT license, as ComposeUI is. See [LICENSE](LICENSE).
