"""Runs on this computer under Windows: a watcher, detached from the app, runs each command.

Windows has neither ``sh``, ``setsid`` nor ``/proc``: nothing here uses ``run.sh``. The run folder
has the same files as on Linux where they mean the same, so that the rest of the library reads them
alike. ``specs/WindowsStart.tla`` and ``specs/WindowsEnd.tla`` check the protocol between the
watcher, the apps and the cancels.
"""
