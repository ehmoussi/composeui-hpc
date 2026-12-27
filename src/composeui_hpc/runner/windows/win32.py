"""The calls of Windows that ``system.py`` declares, with ``ctypes``: nothing to install."""

from __future__ import annotations

import sys

if sys.platform == "win32":
    import contextlib
    import ctypes
    import json
    import msvcrt
    import os
    import subprocess
    import threading
    import time
    from ctypes import wintypes
    from pathlib import Path
    from typing import TYPE_CHECKING, BinaryIO, Optional

    import attrs
    from typing_extensions import override

    from composeui_hpc.runner.windows.command import Program, command_line
    from composeui_hpc.runner.windows.main import MAIN
    from composeui_hpc.runner.windows.packaged import (
        OF_A_WATCHER,
        ROLE,
        executable,
        without_package,
    )
    from composeui_hpc.runner.windows.system import (
        Command,
        Job,
        ProcessId,
        Started,
        System,
        Way,
    )

    if TYPE_CHECKING:
        from collections.abc import Generator, Mapping, Sequence

    _KERNEL = ctypes.WinDLL("kernel32", use_last_error=True)
    _DLL_FOLDER_LOCK = threading.Lock()

    # the flags of a process that starts
    _SUSPENDED = 0x4
    _NEW_GROUP = 0x200
    _UNICODE_VARIABLES = 0x400
    _EXTENDED = 0x80000
    _BREAKAWAY = 0x01000000
    _NO_WINDOW = 0x08000000
    _USE_HANDLES = 0x100
    _JOB_LIST = 0x2000D
    _HANDLE_LIST = 0x20002
    # what a process may be opened for
    _TERMINATE = 0x1
    _QUERY = 0x1000
    _SYNCHRONIZE = 0x100000
    # a job
    _ACCOUNTING = 1
    _PROCESS_LIST = 3
    _EXTENDED_LIMITS = 9
    _LIMIT_AFFINITY = 0x10
    _LIMIT_KILL_ON_CLOSE = 0x2000
    _EXIT_ENDED = 137  # what a shell gives for a process that was killed
    _EXIT_BREAK = 0xC000013A  # what Windows gives for a process that Ctrl+Break ended

    _WAIT_ENDED = 0
    _CTRL_BREAK = 1
    _STAY_AWAKE = 0x80000001  # until this thread ends, the computer doesn't sleep by itself
    _CONSOLE_S = 2.0  # how long the console of a process that has just started may take

    class _BasicLimits(ctypes.Structure):
        _fields_ = (
            ("per_process_time", ctypes.c_int64),
            ("per_job_time", ctypes.c_int64),
            ("flags", wintypes.DWORD),
            ("minimum_working_set", ctypes.c_size_t),
            ("maximum_working_set", ctypes.c_size_t),
            ("active_processes", wintypes.DWORD),
            ("affinity", ctypes.c_size_t),
            ("priority_class", wintypes.DWORD),
            ("scheduling_class", wintypes.DWORD),
        )

    class _Limits(ctypes.Structure):
        _fields_ = (
            ("basic", _BasicLimits),
            ("io", ctypes.c_uint64 * 6),
            ("process_memory", ctypes.c_size_t),
            ("job_memory", ctypes.c_size_t),
            ("peak_process_memory", ctypes.c_size_t),
            ("peak_job_memory", ctypes.c_size_t),
        )

    class _Accounting(ctypes.Structure):
        _fields_ = (
            ("times", ctypes.c_int64 * 4),
            ("page_faults", wintypes.DWORD),
            ("total_processes", wintypes.DWORD),
            ("active_processes", wintypes.DWORD),
            ("terminated_processes", wintypes.DWORD),
        )

    class _ProcessList(ctypes.Structure):
        _fields_ = (
            ("assigned", wintypes.DWORD),
            ("listed", wintypes.DWORD),
            ("pids", ctypes.c_size_t * 4096),
        )

    class _StartupInfo(ctypes.Structure):
        _fields_ = (
            ("size", wintypes.DWORD),
            ("reserved", wintypes.LPWSTR),
            ("desktop", wintypes.LPWSTR),
            ("title", wintypes.LPWSTR),
            ("position", wintypes.DWORD * 7),
            ("flags", wintypes.DWORD),
            ("show_window", wintypes.WORD),
            ("reserved_size", wintypes.WORD),
            ("reserved_bytes", ctypes.c_void_p),
            ("stdin", wintypes.HANDLE),
            ("stdout", wintypes.HANDLE),
            ("stderr", wintypes.HANDLE),
            ("attributes", ctypes.c_void_p),
        )

    class _ProcessInformation(ctypes.Structure):
        _fields_ = (
            ("process", wintypes.HANDLE),
            ("thread", wintypes.HANDLE),
            ("pid", wintypes.DWORD),
            ("thread_id", wintypes.DWORD),
        )

    _HANDLE = wintypes.HANDLE
    _POINTER = ctypes.c_void_p
    _DWORD = wintypes.DWORD
    _BOOL = wintypes.BOOL
    for _name, _result, _arguments in (
        ("CreateJobObjectW", _HANDLE, (_POINTER, wintypes.LPCWSTR)),
        ("SetInformationJobObject", _BOOL, (_HANDLE, ctypes.c_int, _POINTER, _DWORD)),
        ("QueryInformationJobObject", _BOOL, (_HANDLE, ctypes.c_int, _POINTER, _DWORD, _POINTER)),
        ("IsProcessInJob", _BOOL, (_HANDLE, _HANDLE, _POINTER)),
        ("QueryFullProcessImageNameW", _BOOL, (_HANDLE, _DWORD, wintypes.LPWSTR, _POINTER)),
        ("TerminateJobObject", _BOOL, (_HANDLE, wintypes.UINT)),
        ("CloseHandle", _BOOL, (_HANDLE,)),
        ("GetCurrentProcess", _HANDLE, ()),
        ("OpenProcess", _HANDLE, (_DWORD, _BOOL, _DWORD)),
        ("TerminateProcess", _BOOL, (_HANDLE, wintypes.UINT)),
        ("GetExitCodeProcess", _BOOL, (_HANDLE, _POINTER)),
        ("GetProcessTimes", _BOOL, (_HANDLE, *(_POINTER,) * 4)),
        ("GetProcessAffinityMask", _BOOL, (_HANDLE, _POINTER, _POINTER)),
        ("WaitForSingleObject", _DWORD, (_HANDLE, _DWORD)),
        ("ResumeThread", _DWORD, (_HANDLE,)),
        ("InitializeProcThreadAttributeList", _BOOL, (_POINTER, _DWORD, _DWORD, _POINTER)),
        (
            "UpdateProcThreadAttribute",
            _BOOL,
            (_POINTER, _DWORD, ctypes.c_size_t, _POINTER, ctypes.c_size_t, _POINTER, _POINTER),
        ),
        ("DeleteProcThreadAttributeList", None, (_POINTER,)),
        (
            "CreateProcessW",
            _BOOL,
            (
                *(wintypes.LPCWSTR, wintypes.LPWSTR, _POINTER, _POINTER, _BOOL, _DWORD, _POINTER),
                *(wintypes.LPCWSTR, _POINTER, _POINTER),
            ),
        ),
        ("FreeConsole", _BOOL, ()),
        ("AttachConsole", _BOOL, (_DWORD,)),
        ("GenerateConsoleCtrlEvent", _BOOL, (_DWORD, _DWORD)),
        ("QueryUnbiasedInterruptTime", _BOOL, (_POINTER,)),
        ("SetThreadExecutionState", _DWORD, (_DWORD,)),
        ("GetDllDirectoryW", _DWORD, (_DWORD, wintypes.LPWSTR)),
        ("SetDllDirectoryW", _BOOL, (wintypes.LPCWSTR,)),
    ):
        _function = getattr(_KERNEL, _name)
        _function.restype = _result
        _function.argtypes = _arguments

    def _checked(result: Optional[int]) -> int:
        """Return what a call returned, or raise the ``OSError`` of its failure, 0."""
        if not result:
            raise ctypes.WinError(ctypes.get_last_error())
        return result

    def _created(handle: int) -> int:
        """Return the creation time of a process, in tenths of a microsecond since 1601."""
        times = [wintypes.FILETIME() for _ in range(4)]
        _checked(_KERNEL.GetProcessTimes(handle, *map(ctypes.byref, times)))
        return int(times[0].dwHighDateTime << 32 | times[0].dwLowDateTime)

    @contextlib.contextmanager
    def _own_dll_folder() -> Generator[None]:
        """Start a program that doesn't look for its DLLs among those of a packaged app.

        PyInstaller names its folder for the whole process, and a program that starts gets it.
        """
        if executable() is None:
            yield
            return
        with _DLL_FOLDER_LOCK:
            folder = ctypes.create_unicode_buffer(1 << 15)
            _KERNEL.GetDllDirectoryW(len(folder), folder)
            _KERNEL.SetDllDirectoryW(None)
            try:
                yield
            finally:
                _KERNEL.SetDllDirectoryW(folder.value or None)

    def _has_ended(handle: int, seconds: float = 0) -> bool:
        return bool(_KERNEL.WaitForSingleObject(handle, round(seconds * 1000)) == _WAIT_ENDED)

    def _end_batch_files(job: int) -> None:
        """End each ``cmd.exe`` of a job, and nothing that it started.

        After Ctrl+Break, it would go on with the next line of its batch file: it asks whether to
        stop, and reads no answer.
        """
        processes = _ProcessList()
        _KERNEL.QueryInformationJobObject(
            job, _PROCESS_LIST, ctypes.byref(processes), ctypes.sizeof(processes), None
        )
        for pid in processes.pids[: processes.listed]:
            handle = _KERNEL.OpenProcess(_TERMINATE | _QUERY, 0, pid)
            if not handle:
                continue
            inside, name = _BOOL(), ctypes.create_unicode_buffer(1 << 15)
            size = _DWORD(len(name))
            _KERNEL.IsProcessInJob(handle, job, ctypes.byref(inside))  # its number can be reused
            _KERNEL.QueryFullProcessImageNameW(handle, 0, name, ctypes.byref(size))
            if inside.value and Path(name.value).name.lower() == "cmd.exe":
                _KERNEL.TerminateProcess(handle, _EXIT_BREAK)
            _KERNEL.CloseHandle(handle)

    @attrs.define
    class _Win32Command(Command):
        """A process of a job, and its first thread, which waits for ``resume``."""

        _handle: int
        _thread: int
        _process: ProcessId
        _job: int

        @property
        @override
        def process(self) -> ProcessId:
            return self._process

        @override
        def resume(self) -> None:
            _KERNEL.ResumeThread(self._thread)
            _KERNEL.CloseHandle(self._thread)

        @override
        def ended(self, seconds: float) -> Optional[int]:
            if not _has_ended(self._handle, seconds):
                return None
            code = _DWORD()
            _checked(_KERNEL.GetExitCodeProcess(self._handle, ctypes.byref(code)))
            _KERNEL.CloseHandle(self._handle)
            return code.value

        @override
        def interrupt(self) -> None:
            # only a program of the same console can send it: the watcher joins it for a moment
            _KERNEL.FreeConsole()
            until = time.monotonic() + _CONSOLE_S
            while not _KERNEL.AttachConsole(self._process.pid):
                # a program with windows only has no console: it is ended after the grace
                if time.monotonic() >= until or _has_ended(self._handle):
                    return
                time.sleep(0.05)
            _end_batch_files(self._job)
            _KERNEL.GenerateConsoleCtrlEvent(_CTRL_BREAK, self._process.pid)
            _KERNEL.FreeConsole()

    class _Win32Job(Job):
        """A job that Windows ends with its last handle: this one, which no process inherits."""

        def __init__(self, cores: Sequence[int]) -> None:
            self._handle = _checked(_KERNEL.CreateJobObjectW(None, None))
            limits = _Limits()
            limits.basic.flags = _LIMIT_KILL_ON_CLOSE | _LIMIT_AFFINITY
            limits.basic.affinity = sum(1 << core for core in cores)
            _checked(
                _KERNEL.SetInformationJobObject(
                    self._handle, _EXTENDED_LIMITS, ctypes.byref(limits), ctypes.sizeof(limits)
                )
            )

        @override
        def start(
            self,
            program: Program,
            environment: Mapping[str, str],
            folder: Path,
            log: BinaryIO,
            errors: Optional[BinaryIO] = None,
        ) -> Command:
            shell = os.path.join(os.environ["SYSTEMROOT"], "System32", "cmd.exe")  # noqa: PTH118
            application, line = command_line(program, shell)
            variables = "".join(f"{name}={environment[name]}\0" for name in sorted(environment))
            information = _ProcessInformation()
            with Path(os.devnull).open("rb") as nothing:
                output = msvcrt.get_osfhandle(log.fileno())
                told = msvcrt.get_osfhandle((log if errors is None else errors).fileno())
                silence = msvcrt.get_osfhandle(nothing.fileno())
                startup = _StartupInfo()
                startup.size = ctypes.sizeof(startup)
                startup.flags = _USE_HANDLES
                startup.stdin, startup.stdout, startup.stderr = silence, output, told
                # in the job from its creation: there is no moment when it could escape it. It
                # inherits these handles, and no other
                jobs = (_HANDLE * 1)(self._handle)
                # Windows refuses a handle that is there twice
                inherited = sorted({output, told, silence})
                handles = (_HANDLE * len(inherited))(*inherited)
                size = ctypes.c_size_t()
                _KERNEL.InitializeProcThreadAttributeList(None, 2, 0, ctypes.byref(size))
                attributes = ctypes.create_string_buffer(size.value)
                _checked(
                    _KERNEL.InitializeProcThreadAttributeList(attributes, 2, 0, ctypes.byref(size))
                )
                try:
                    for key, values in ((_JOB_LIST, jobs), (_HANDLE_LIST, handles)):
                        _checked(
                            _KERNEL.UpdateProcThreadAttribute(
                                attributes, 0, key, values, ctypes.sizeof(values), None, None
                            )
                        )
                    startup.attributes = ctypes.addressof(attributes)
                    for handle in inherited:
                        os.set_handle_inheritable(handle, True)  # noqa: FBT003 (positional only)
                    with _own_dll_folder():
                        _checked(
                            _KERNEL.CreateProcessW(
                                application,
                                ctypes.create_unicode_buffer(line),
                                None,
                                None,
                                1,
                                _SUSPENDED
                                | _NEW_GROUP
                                | _UNICODE_VARIABLES
                                | _EXTENDED
                                | _NO_WINDOW,
                                ctypes.create_unicode_buffer(variables + "\0"),
                                str(folder),
                                ctypes.byref(startup),
                                ctypes.byref(information),
                            )
                        )
                finally:
                    _KERNEL.DeleteProcThreadAttributeList(attributes)
            process = ProcessId(information.pid, _created(information.process))
            return _Win32Command(information.process, information.thread, process, self._handle)

        @override
        def count(self) -> int:
            accounting = _Accounting()
            _checked(
                _KERNEL.QueryInformationJobObject(
                    self._handle,
                    _ACCOUNTING,
                    ctypes.byref(accounting),
                    ctypes.sizeof(accounting),
                    None,
                )
            )
            return int(accounting.active_processes)

        @override
        def end(self) -> None:
            _KERNEL.TerminateJobObject(self._handle, _EXIT_ENDED)

        @override
        def close(self) -> None:
            _KERNEL.CloseHandle(self._handle)

    class _Child(Started):
        """A watcher that this process started."""

        def __init__(self, process: subprocess.Popen[bytes]) -> None:
            self._process = process

        @override
        def ended(self) -> bool:
            return self._process.poll() is not None

        def __del__(self) -> None:
            # it outlives this object on purpose: Popen would warn of a process left behind
            self._process.returncode = self._process.returncode or 0

    class _Other(Started):
        """A watcher that Windows' management service started."""

        def __init__(self, system: Win32, process: Optional[ProcessId]) -> None:
            self._system = system
            self._process = process

        @override
        def ended(self) -> bool:
            return self._process is None or not self._system.goes_on(self._process)

    # The service starts a process with the user's own variables: it gets this one's. They come on
    # the standard input, in ASCII: a command line, other programs can read.
    _SERVICE = """$ErrorActionPreference = 'Stop'
$given = [Console]::In.ReadToEnd() | ConvertFrom-Json
$startup = New-CimInstance -ClientOnly -ClassName Win32_ProcessStartup -Property @{
  ShowWindow = [uint16]0; EnvironmentVariables = [string[]]$given.variables }
$made = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
  CommandLine = $given.line; CurrentDirectory = $given.folder
  ProcessStartupInformation = $startup }
if ($made.ReturnValue -ne 0) { exit 1 }
Write-Output $made.ProcessId
"""
    _SERVICE_S = 60

    class Win32(System):
        """The calls of this computer's Windows."""

        @override
        def myself(self) -> ProcessId:
            return ProcessId(os.getpid(), _created(_KERNEL.GetCurrentProcess()))

        def _open(self, process: ProcessId, access: int) -> Optional[int]:
            """Open ``process``, or return ``None`` when it is gone.

            Windows lets a user open their own processes: one that it refuses isn't the run's.
            """
            handle = _KERNEL.OpenProcess(access | _QUERY | _SYNCHRONIZE, 0, process.pid)
            if not handle:
                return None
            if _created(handle) == process.created and not _has_ended(handle):
                return int(handle)
            _KERNEL.CloseHandle(handle)
            return None

        @override
        def goes_on(self, process: ProcessId) -> bool:
            handle = self._open(process, 0)
            if handle is None:
                return False
            _KERNEL.CloseHandle(handle)
            return True

        @override
        def kill(self, process: ProcessId) -> None:
            handle = self._open(process, _TERMINATE)
            if handle is not None:
                _KERNEL.TerminateProcess(handle, _EXIT_ENDED)
                _KERNEL.CloseHandle(handle)

        @override
        def cores(self) -> tuple[int, ...]:
            mine, all_of_them = ctypes.c_size_t(), ctypes.c_size_t()
            _checked(
                _KERNEL.GetProcessAffinityMask(
                    _KERNEL.GetCurrentProcess(), ctypes.byref(mine), ctypes.byref(all_of_them)
                )
            )
            return tuple(core for core in range(64) if mine.value >> core & 1)

        @override
        def new_job(self, cores: Sequence[int]) -> Job:
            return _Win32Job(cores)

        @override
        def start_watcher(self, arguments: Sequence[str], way: Way) -> Optional[Started]:
            program, variables = _main_program()
            command = [*program, *arguments]
            if way is Way.service:
                return self._start_by_service(command, variables)
            try:
                with _own_dll_folder():
                    process = subprocess.Popen(  # noqa: S603 (this Python, on this package's file)
                        command,
                        creationflags=_NO_WINDOW | (_BREAKAWAY if way is Way.detached else 0),
                        env=variables,
                        cwd=Path(program[0]).parent,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
            except PermissionError:
                return None
            return _Child(process)

        def _start_by_service(
            self, command: Sequence[str], variables: Mapping[str, str]
        ) -> Optional[Started]:
            given = json.dumps(
                {
                    "line": subprocess.list2cmdline(command),
                    "folder": str(Path(command[0]).parent),
                    "variables": [f"{name}={value}" for name, value in variables.items()],
                }
            )
            try:
                with _own_dll_folder():
                    service = subprocess.Popen(  # noqa: S603 (a constant script)
                        ["powershell", "-NoProfile", "-NonInteractive", "-Command", _SERVICE],  # noqa: S607
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        creationflags=_NO_WINDOW,
                    )
            except OSError:
                return None
            with service:
                try:
                    output, _ = service.communicate(given.encode("ascii"), _SERVICE_S)
                except (OSError, subprocess.TimeoutExpired):
                    service.kill()
                    return None
            pid = output.strip()
            if service.returncode != 0 or not pid.isdigit():
                return None
            handle = _KERNEL.OpenProcess(_QUERY | _SYNCHRONIZE, 0, int(pid))
            if not handle:
                return _Other(self, None)
            process = ProcessId(int(pid), _created(handle))
            _KERNEL.CloseHandle(handle)
            return _Other(self, process)

        @override
        def ends_with_its_starter(self) -> bool:
            inside = _BOOL()
            _checked(
                _KERNEL.IsProcessInJob(_KERNEL.GetCurrentProcess(), None, ctypes.byref(inside))
            )
            if not inside.value:
                return False
            limits = _Limits()
            _checked(
                _KERNEL.QueryInformationJobObject(
                    None, _EXTENDED_LIMITS, ctypes.byref(limits), ctypes.sizeof(limits), None
                )
            )
            return bool(limits.basic.flags & _LIMIT_KILL_ON_CLOSE)

        @override
        def elapsed(self) -> float:
            ticks = ctypes.c_uint64()
            _KERNEL.QueryUnbiasedInterruptTime(ctypes.byref(ticks))
            return ticks.value / 10**7

        @override
        def keep_awake(self) -> None:
            _KERNEL.SetThreadExecutionState(_STAY_AWAKE)

    def _main_program() -> tuple[tuple[str, str], dict[str, str]]:
        """Return the start of the command that runs ``main.py``, and its variables.

        A packaged app starts itself, with files of its own: those of the app can go before.
        The ``python.exe`` of a virtual environment starts the real one in a job, and ends it with
        itself. The real one is started at once, and told of the environment, as
        ``multiprocessing`` does.
        """
        packaged = executable()
        if packaged is not None:
            return (packaged, ROLE), {**without_package(os.environ), **OF_A_WATCHER}
        variables = dict(os.environ)
        real = getattr(sys, "_base_executable", None)
        if isinstance(real, str) and real and real != sys.executable:
            variables["__PYVENV_LAUNCHER__"] = sys.executable
            return (real, str(MAIN)), variables
        return (sys.executable, str(MAIN)), variables
