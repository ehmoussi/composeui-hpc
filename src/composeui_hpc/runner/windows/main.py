"""The program that an app starts on Windows, by the path of this file: a watcher, or a log reader.

python main.py watch <launch, in JSON>
python main.py log <run folder> <offset>
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from composeui_hpc.runner.providers.base import LOG_GONE
from composeui_hpc.runner.serialization import from_json
from composeui_hpc.runner.windows.bookings import bookings_folder
from composeui_hpc.runner.windows.system import System, this_system
from composeui_hpc.runner.windows.watcher import Launch, follow_log, watch

WATCH = "watch"
FOLLOW = "log"
MAIN = Path(__file__)


def main(arguments: list[str], system: System) -> int:
    """Watch a run or follow its log, as ``arguments`` say; return the exit code."""
    role, *rest = arguments
    if role == WATCH:
        # its own: Windows can't rename or remove a folder that a process works in
        os.chdir(bookings_folder())
        watch(system, from_json(rest[0], Launch))
        return 0
    # a packaged app with windows only has no sys.stdout
    out = open(1, "wb") if sys.stdout is None else sys.stdout.buffer  # noqa: SIM115

    def write(part: bytes) -> None:
        out.write(part)
        out.flush()

    there = follow_log(system, Path(rest[0]), int(rest[1]), write)
    return 0 if there else LOG_GONE


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], this_system()))
