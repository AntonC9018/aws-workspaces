#!/usr/bin/env python3
"""Windows counterparts of the systemd, flock and process-group features used by the Linux helpers."""
import contextlib
import ctypes
from ctypes import wintypes
import msvcrt
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
import winreg
from xml.sax.saxutils import escape

ROOT = Path("C:/coder")
LEASE_STATE = Path("C:/ProgramData/coder-workspace/lease.json")
USER = "Administrator"
JOBS = Path("C:/Users") / USER / ".local/state/coder-jobs"
BOOT_KEY = r"SOFTWARE\CoderWorkspaceBoot"
JOB_START_TIMEOUT = 60

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
ntdll = ctypes.WinDLL("ntdll")
advapi32 = ctypes.WinDLL("advapi32")


@contextlib.contextmanager
def exclusive_lock(path, *, blocking=True):
    """Hold a lock that disappears with its process; yield False if another process has it."""
    with open(path, "a+b") as handle:
        while True:
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if not blocking:
                    yield False
                    return
                time.sleep(0.05)
        try:
            yield True
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def retry_sharing(operation):
    """Retry while another process briefly has the file open, which blocks replacement on Windows."""
    for _ in range(100):
        try:
            return operation()
        except PermissionError:
            time.sleep(0.05)
    return operation()


def boot_id():
    """Identify this boot by a volatile registry key, which Windows discards at shutdown.

    Callers must hold the lease lock, because the first call after a boot creates the identifier.
    """
    key = wintypes.HKEY()
    volatile, all_access = 1, winreg.KEY_ALL_ACCESS
    status = advapi32.RegCreateKeyExW(wintypes.HKEY(winreg.HKEY_LOCAL_MACHINE), BOOT_KEY, 0, None,
                                      volatile, all_access, None, ctypes.byref(key), None)
    if status:
        raise ctypes.WinError(status)
    advapi32.RegCloseKey(key)
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, BOOT_KEY, 0, all_access) as handle:
        try:
            return winreg.QueryValueEx(handle, "id")[0]
        except FileNotFoundError:
            value = str(uuid.uuid4())
            winreg.SetValueEx(handle, "id", 0, winreg.REG_SZ, value)
            return value


def power_off():
    subprocess.run(["shutdown", "/s", "/f", "/t", "0"], check=True)


# Jobs. The supervisor holds running.lock for its whole life, so a crash cannot leave a job looking active.

def job_active(job):
    lock = JOBS / job / "running.lock"
    if not lock.exists():
        return False
    with exclusive_lock(lock, blocking=False) as acquired:
        return not acquired


def active_jobs():
    if not JOBS.exists():
        return []
    return sorted(path.name for path in JOBS.iterdir() if job_active(path.name))


class ProcessTree:
    """A command whose descendants all die with it, using a Windows job object."""

    class _BasicLimits(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class _ExtendedLimits(ctypes.Structure):
        pass

    _ExtendedLimits._fields_ = [("BasicLimitInformation", _BasicLimits), ("IoInfo", ctypes.c_uint64 * 6),
                                ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                                ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]
    _KILL_ON_CLOSE = 0x2000
    _EXTENDED_LIMIT_INFORMATION = 9
    _CREATE_SUSPENDED = 0x4

    def __init__(self, command, log):
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        self._job = wintypes.HANDLE(kernel32.CreateJobObjectW(None, None))
        if not self._job:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            limits = self._ExtendedLimits()
            limits.BasicLimitInformation.LimitFlags = self._KILL_ON_CLOSE
            if not kernel32.SetInformationJobObject(self._job, self._EXTENDED_LIMIT_INFORMATION,
                                                    ctypes.byref(limits), ctypes.sizeof(limits)):
                raise ctypes.WinError(ctypes.get_last_error())
            # CreateProcess only appends .exe; which() also resolves .cmd and .bat through PATHEXT.
            executable = shutil.which(command[0]) or command[0]
            self._process = subprocess.Popen([executable, *command[1:]], stdin=subprocess.DEVNULL, stdout=log,
                                             stderr=subprocess.STDOUT, creationflags=self._CREATE_SUSPENDED)
            # Join the job before the first instruction runs, so no descendant can escape it.
            handle = wintypes.HANDLE(int(self._process._handle))
            if not kernel32.AssignProcessToJobObject(self._job, handle):
                error = ctypes.WinError(ctypes.get_last_error())
                self._process.kill()
                raise error
            ntdll.NtResumeProcess(handle)
        except BaseException:
            self.close()
            raise

    @property
    def returncode(self):
        return self._process.returncode

    def poll(self):
        return self._process.poll()

    def terminate(self):
        kernel32.TerminateJobObject(self._job, 1)
        self._process.wait()

    def close(self):
        """Kill descendants that outlived the command, as systemd does when a unit ends."""
        kernel32.CloseHandle(self._job)


# Scheduled tasks

def _task_xml(command, *, user, persistent):
    executable, *arguments = command
    principal = ("<UserId>S-1-5-18</UserId>" if user == "SYSTEM" else
                 f"<UserId>{escape(user)}</UserId><LogonType>S4U</LogonType>")
    # The past time trigger restarts a dead service within a minute; IgnoreNew makes it a no-op otherwise.
    triggers = """<BootTrigger><Enabled>true</Enabled></BootTrigger>
    <TimeTrigger><StartBoundary>2020-01-01T00:00:00</StartBoundary><Enabled>true</Enabled>
      <Repetition><Interval>PT1M</Interval></Repetition></TimeTrigger>""" if persistent else ""
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <Triggers>{triggers}</Triggers>
  <Principals><Principal id="Author">{principal}<RunLevel>HighestAvailable</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>5</Priority>
  </Settings>
  <Actions Context="Author"><Exec>
    <Command>{escape(str(executable))}</Command>
    <Arguments>{escape(subprocess.list2cmdline([str(item) for item in arguments]))}</Arguments>
  </Exec></Actions>
</Task>
"""


def _schtasks(*args):
    result = subprocess.run(["schtasks", *args], capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(f"schtasks {args[0]} failed: {(result.stderr or result.stdout).strip()}")


def _run_task(name, xml):
    descriptor, path = tempfile.mkstemp(suffix=".xml")
    os.close(descriptor)
    try:
        Path(path).write_text(xml, encoding="utf-16")
        _schtasks("/create", "/tn", name, "/xml", path, "/f")
    finally:
        os.unlink(path)
    _schtasks("/run", "/tn", name)


def start_job_supervisor(job, command):
    """Start a job's supervisor and return once it holds the job's lock.

    A scheduled task detaches it from the SSH session, whose processes die when it disconnects.
    """
    _run_task(job, _task_xml(command, user=USER, persistent=False))
    try:
        deadline = time.monotonic() + JOB_START_TIMEOUT
        while not (job_active(job) or (JOBS / job / "result.json").exists()):
            if time.monotonic() > deadline:
                raise RuntimeError(f"Job {job} did not start within {JOB_START_TIMEOUT} seconds")
            time.sleep(0.1)
    finally:
        # Deleting a task definition leaves its running instance alone.
        _schtasks("/delete", "/tn", job, "/f")


SERVICES = {
    "coder-lease": ("SYSTEM", [sys.executable, ROOT / "bin/workspace_lease.py", "watch"]),
    "coder-workspace": (USER, ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                               "-File", ROOT / "coder-agent.ps1"]),
}


def install_service(name):
    """Register and start a service, leaving an unchanged running one alone."""
    user, command = SERVICES[name]
    xml = _task_xml(command, user=user, persistent=True)
    installed = ROOT / "services" / (name + ".xml")
    if installed.exists() and installed.read_text(encoding="utf-8") == xml:
        return
    installed.parent.mkdir(exist_ok=True)
    _run_task(name, xml)
    installed.write_text(xml, encoding="utf-8")


def remove_services():
    for name in SERVICES:
        _schtasks("/end", "/tn", name)
        _schtasks("/delete", "/tn", name, "/f")
        (ROOT / "services" / (name + ".xml")).unlink()


if __name__ == "__main__":
    action, *names = sys.argv[1:]
    if action == "install-service":
        install_service(*names)
    elif action == "remove-services":
        remove_services()
    else:
        raise ValueError(f"Unknown action: {action}")
