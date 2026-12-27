"""An app for ``test_packaged.py`` to package: it starts a run and waits, or follows its log.

    start: start the tests' solver, write the run's folder into "started", then wait to be killed
    log: write what the command of ``follow_log`` prints into "log"

It knows nothing of the watcher: it writes "window-<pid>" beside its ``.exe`` where an app would
open its window, before it imports ``composeui_hpc``.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path, PurePosixPath

Path(sys.argv[0]).absolute().with_name(f"window-{os.getpid()}").touch()

import composeui_hpc as hpc  # noqa: E402 (after the window)


def main(folder: Path, kind: str, *arguments: str) -> None:
    """Do what ``kind`` says, with the machine whose folders are in ``folder``."""
    root = PurePosixPath(folder.as_posix())
    machine = hpc.Machine(
        name="local",
        kind=hpc.Local(),
        workspace=root / "workspace",
        tmpdir=root,
        environments=(hpc.Environment(name="dev", path=root),),
    )
    provider = hpc.provider_for(machine)
    if kind == "start":
        request = hpc.RunRequest(
            machine="local",
            environment="dev",
            command=hpc.Command(arguments[0], arguments[1:]),
            input_folder=hpc.LocalPath(str(folder)),
        )
        ref = provider.start(provider.new_attempt(request))
        (folder / "started.tmp").write_text(str(ref.folder))
        (folder / "started.tmp").replace(folder / "started")
        time.sleep(600)
    else:
        argv = provider.follow_log(hpc.RunRef("local", PurePosixPath(arguments[0])))
        done = subprocess.run(argv, stdout=subprocess.PIPE, check=True)  # noqa: S603 (the provider's)
        (folder / "log").write_bytes(done.stdout)


if __name__ == "__main__":
    main(Path(sys.argv[1]), *sys.argv[2:])
