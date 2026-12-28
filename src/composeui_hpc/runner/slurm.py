"""What this computer sends to a SLURM cluster: the options of ``sbatch``, and the remote script."""

from __future__ import annotations

from importlib import resources
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from composeui_hpc.runner.model import Slurm

REMOTE = (resources.files("composeui_hpc.runner") / "slurm_remote.py").read_text("ascii")
"""``slurm_remote.py``, which the login node's ``python3`` runs."""


def remote_command(*arguments: str) -> list[str]:
    """Return the argv that runs ``slurm_remote.py`` on the login node."""
    return ["python3", "-c", REMOTE, *arguments]


def cluster_options(cluster: Slurm) -> list[str]:
    """Return the options of ``sbatch`` that each run of ``cluster`` gets, whatever it asks for.

    The machine's own ``options`` come first: ``sbatch`` keeps the last one of a name.
    """
    options = [*cluster.options]
    for name in ("partition", "account", "qos", "constraint"):
        value = getattr(cluster, name)
        if value is not None:
            options.append(f"--{name}={value}")
    if not any(option.split("=")[0] == "--nodes" for option in cluster.options):
        options.append("--nodes=1")
    return options
