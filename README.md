# ComposeUI HPC

Send long computations to a server, and get the results back later. A computation runs
detached, on a Linux server over SSH or on your computer: the program that started it can close,
and find the run again later.

![The example app: the table of the runs, and the log of the run that goes on](docs/images/runs-web.png)

*The [example app](docs/examples-guide.md), on the web. The same app also runs on the desktop (Qt)
and in a terminal (Textual).*

ComposeUI HPC is made for [ComposeUI](https://github.com/ehmoussi/composeui) apps, but you don't
need ComposeUI to use it. Its runner layer depends only on `attrs` and `cattrs`: any Python app,
script or command line can use it. With ComposeUI, the app layer adds ready-made views of the runs
and the machines.

> **Status:** early. You can run computations on a Linux server over SSH or on your computer,
> with or without ComposeUI. WSL, SLURM and the `composeui-hpc` command are planned. The API can
> change in any release: see [the changelog](CHANGELOG.md).

## Installation

ComposeUI HPC needs Python 3.9 or newer. It is not on PyPI yet: install it from GitHub,
or from a clone of the repository.

```bash
pip install "composeui-hpc @ git+https://github.com/ehmoussi/composeui-hpc.git"
pip install "composeui-hpc[ui] @ git+https://github.com/ehmoussi/composeui-hpc.git"
pip install .            # from a clone: the runner layer, attrs and cattrs only
pip install ".[ui]"      # from a clone, with ComposeUI, for the app layer
```

The `ui` extra installs ComposeUI from GitHub, at a commit after its 0.5.0: ComposeUI HPC uses
form rows that no release of ComposeUI has yet.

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
