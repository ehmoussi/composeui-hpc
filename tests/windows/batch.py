"""The few lines of ``cmd.exe`` that the tests use in a setup, for the fake Windows of Linux."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def main(script: str) -> int:
    """Run the lines of ``script`` in order, and return the exit code."""
    for line in Path(script).read_text(encoding="utf-8").splitlines():
        word, _, rest = line.partition(" ")
        if word == "set":
            name, _, value = rest.partition("=")
            os.environ[name] = value
        elif word == "echo":
            sys.stdout.write(f"{rest}\n")
            sys.stdout.flush()
        elif line.startswith("exit /b "):
            return int(rest.split()[1])
        elif line.startswith("cmd /u"):
            text = "".join(f"{name}={value}\r\n" for name, value in os.environ.items())
            Path(line.split('"')[1]).write_bytes(text.encode("utf-16-le"))
        elif line.startswith('"'):
            subprocess.run([part for part in line.split('"') if part.strip()], check=False)  # noqa: S603
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
