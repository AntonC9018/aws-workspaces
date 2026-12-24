"""Windows Server workers: scheduled-task jobs, EC2Launch bootstrap and tar transfers."""
from __future__ import annotations

import base64
import gzip
import json
from pathlib import Path
import re
import subprocess
import tarfile

from coder_workspace.guests.base import BRIDGE_PORT, Guest, UNITY_FILE_STORE_ENV
from coder_workspace.providers.base import Instance

ROOT = "C:/coder"
# cmd.exe, the SSH shell, does not accept forward slashes in a command name.
PYTHON = r"C:\coder\python\python.exe"
POWERSHELL = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass"]
USERDATA_PAYLOAD_RE = re.compile(rb"FromBase64String\('([A-Za-z0-9+/=]+)'\)")

INSTALL_FILES = r'''
import json, os, pathlib, sys
for name, content in json.load(sys.stdin).items():
    path = pathlib.Path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(content, encoding="utf-8", newline="")
    os.replace(temp, path)
'''
BOOTSTRAP_PROBE = r'''
import pathlib, sys
sys.exit(0 if pathlib.Path("C:/coder/bootstrap-status.txt").exists() else "Windows bootstrap is still running")
'''
RECEIVE_DIRECTORY = r'''
import sys, tarfile
with tarfile.open(fileobj=sys.stdin.buffer, mode="r|gz") as archive:
    archive.extractall(sys.argv[1], filter="data")
'''
SEND_DIRECTORY = r'''
import sys, tarfile
with tarfile.open(fileobj=sys.stdout.buffer, mode="w|gz", compresslevel=1) as archive:
    archive.add(sys.argv[1], arcname=".")
'''
RUN_UNITY = r'''
import json, os, shutil, subprocess, sys
request = json.load(sys.stdin)
os.environ.update(item.split("=", 1) for item in request["env"])
try:
    sys.exit(subprocess.run([shutil.which("unity"), *request["args"]], stdin=subprocess.DEVNULL,
                            timeout=request["timeout"]).returncode)
except subprocess.TimeoutExpired:
    sys.exit("Unity CLI timed out")
'''
LIST_JOBS = r'''
import os, subprocess, sys
helper, *args = sys.argv[1:]
# The first connect installs the helper, so no job can have started without it.
if os.path.exists(helper):
    sys.exit(subprocess.call([sys.executable, helper, "active", *args]))
print("[]")
'''
# A file needs no quoting and may exceed the command-line limit. Windows PowerShell reads one without a
# byte order mark in a legacy code page.
RUN_POWERSHELL = r'''
import pathlib, subprocess, sys
path = pathlib.Path("C:/coder/controller-script.ps1")
path.write_text(sys.stdin.buffer.read().decode(), encoding="utf-8-sig")
try:
    sys.exit(subprocess.run([*sys.argv[1:], "-File", str(path)], stdin=subprocess.DEVNULL).returncode)
finally:
    path.unlink()
'''
CHOCOLATEY_URL = "https://packages.chocolatey.org/chocolatey.2.8.0.nupkg"
CHOCOLATEY_HASH = "ee434a25ee80583a667647f117bd9d18dfce4aefbb3b17bf05f5a54a63641a93"
INSTALL_CHOCOLATEY = f"""
if (-not (Get-Command choco -ErrorAction SilentlyContinue)) {{
    $stage = New-Item -ItemType Directory -Force "$env:TEMP\\chocolatey-setup"
    Invoke-WebRequest -UseBasicParsing '{CHOCOLATEY_URL}' -OutFile "$stage\\package.zip"
    if ((Get-FileHash "$stage\\package.zip").Hash -ne '{CHOCOLATEY_HASH}') {{ throw 'Chocolatey checksum mismatch' }}
    Expand-Archive -Force "$stage\\package.zip" $stage
    # The installer loads a library that its own process then keeps open, which blocks the cleanup.
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$stage\\tools\\chocolateyInstall.ps1"
    if ($LASTEXITCODE) {{ throw 'Chocolatey setup failed' }}
    Remove-Item -Recurse -Force $stage
}}
"""
CLEAR_UNITY_SESSION = r'''
$sessions = 'AppData\Roaming', 'AppData\Local', 'AppData\LocalLow' | ForEach-Object { "$env:USERPROFILE\$_\unity*" }
$licenses = "$env:ProgramData\Unity\*.ulf", "$env:ProgramData\Unity\*.xml"
Get-Item -Force ($sessions + $licenses + "$env:USERPROFILE\.unity") -ErrorAction SilentlyContinue |
    Remove-Item -Recurse -Force
'''
# Python and Git stay, because the next bootstrap would only install them again.
SANITIZE = CLEAR_UNITY_SESSION + r'''
C:\coder\python\python.exe C:\coder\bin\workspace_windows.py remove-services
if ($LASTEXITCODE) { throw 'Could not remove the worker services' }
Get-Process sshd | Where-Object Path -like '*\Temp\sshd.exe' | Stop-Process -Force
Get-ChildItem -Force C:\coder -Exclude python, controller-script.ps1 | Remove-Item -Recurse -Force
$private = '.config\coder-github', '.gitconfig', '.local\state\coder-jobs', '.cache\coder-transfers', 'projects\snapshots',
    'AppData\Roaming\Microsoft\Windows\PowerShell\PSReadLine' | ForEach-Object { "$env:USERPROFILE\$_" }
$private += "$env:ProgramData\coder-workspace", "$env:ProgramData\ssh\administrators_authorized_keys",
    "$env:ProgramData\ssh\ssh_host_*"
Get-Item -Force $private -ErrorAction SilentlyContinue | Remove-Item -Recurse -Force
# Other processes keep some temporary files open; those hold no worker state.
Remove-Item -Recurse -Force "$env:LOCALAPPDATA\Temp\*", "$env:SystemRoot\Temp\*" -ErrorAction SilentlyContinue
foreach ($log in 'Application', 'Security', 'System') { wevtutil.exe clear-log $log }
# Makes the next boot count as a first boot, so EC2Launch runs the new worker's user data.
& "$env:ProgramFiles\Amazon\EC2Launch\EC2Launch.exe" reset --clean
'''

class WindowsGuest(Guest):
    name = "windows"
    user = "Administrator"
    home = "C:/Users/Administrator"
    helpers = (
        ("workspace_windows.py", "workspace-windows"),
        ("workspace_lease.py", "workspace-lease"),
        ("workspace_job.py", "workspace-job"),
        ("workspace_transfer.py", "workspace-transfer"),
        ("github_credential.py", "workspace-github-credential"),
    )
    default_instance_type = "m7i-flex.large"
    unsupported_instance_types = frozenset({"t3.small"})
    min_disk_gb = 50
    connect_timeout = 900
    boot_allowance = 1500
    can_copy_unity_session = False
    unity_license_files = ("C:/ProgramData/Unity/Unity_lic.ulf",)

    def __init__(self, machine: Instance, ssh_options: list[str]):
        # Windows Server ships an SSH server without post-quantum key exchange, and newer clients warn
        # about that on every command. Older clients do not know the option.
        super().__init__(machine, [*ssh_options, "-o", "IgnoreUnknown=WarnWeakCrypto",
                                   "-o", "WarnWeakCrypto=no-pq-kex"])

    def command_line(self, argv: list[str]) -> str:
        """Carry arguments as base64, which cmd.exe and PowerShell both pass through unchanged."""
        encoded = base64.b64encode(json.dumps(argv).encode()).decode()
        return (f'{PYTHON} -c "import base64,json,subprocess,sys;'
                f"sys.exit(subprocess.call(json.loads(base64.b64decode('{encoded}'))))\"")

    def python_command(self, source: str, *args: str) -> list[str]:
        return [PYTHON, "-c", source, *args]

    def _python_succeeds(self, source: str, *args: str) -> bool:
        command = self.command_line(self.python_command(source, *args))
        return subprocess.run(self.ssh() + [command], capture_output=True).returncode == 0

    def _powershell(self, script: str) -> None:
        """Run a script that stops at the first error or fails with its last program's exit code."""
        lines = ("$ErrorActionPreference = 'Stop'", "$ProgressPreference = 'SilentlyContinue'", script,
                 "exit $LASTEXITCODE")
        self.python(RUN_POWERSHELL, *POWERSHELL, input="\n".join(lines))

    def upload(self, source: Path, target: str) -> None:
        command = self.ssh() + [self.command_line(self.python_command(RECEIVE_DIRECTORY, target))]
        with subprocess.Popen(command, stdin=subprocess.PIPE) as process:
            try:
                with tarfile.open(fileobj=process.stdin, mode="w|gz", compresslevel=1) as archive:
                    archive.add(source, arcname=".")
                process.stdin.close()
            except BrokenPipeError:
                pass  # The worker stopped reading; its exit status below explains why.
        if process.returncode:
            raise subprocess.CalledProcessError(process.returncode, command)

    def download(self, source: str, target: Path) -> None:
        command = self.ssh() + [self.command_line(self.python_command(SEND_DIRECTORY, source))]
        with subprocess.Popen(command, stdout=subprocess.PIPE) as process:
            with tarfile.open(fileobj=process.stdout, mode="r|gz") as archive:
                archive.extractall(target, filter="data")
        if process.returncode:
            raise subprocess.CalledProcessError(process.returncode, command)

    def has_directory(self, path: str) -> bool:
        return self._python_succeeds("import os, sys; sys.exit(not os.path.isdir(sys.argv[1]))", path)

    def release_bridge_port(self) -> None:
        self._powershell(
            f"Get-NetTCPConnection -LocalPort {BRIDGE_PORT} -State Listen -ErrorAction SilentlyContinue | "
            "ForEach-Object { Get-Process -Id $_.OwningProcess } | Where-Object Name -like 'sshd*' | "
            "Stop-Process -Force")

    def _helper_path(self, name: str) -> str:
        return f"{ROOT}/bin/" + {target: filename for filename, target in self.helpers}[name]

    def helper(self, name: str) -> list[str]:
        return [PYTHON, self._helper_path(name)]

    def lease(self, args: list[str], **kwargs) -> subprocess.CompletedProcess:
        return self.remote([*self.helper("workspace-lease"), *args], **kwargs)

    def helpers_installed(self) -> bool:
        return self._python_succeeds("import os, sys; sys.exit(not os.path.isfile(sys.argv[1]))",
                                     self._helper_path("workspace-transfer"))

    def install_helpers(self, helpers: dict[str, str]) -> None:
        self.python(INSTALL_FILES, input=json.dumps(
            {self._helper_path(name): content for name, content in helpers.items()}))

    def bootstrap_finished(self) -> subprocess.CompletedProcess:
        command = self.command_line(self.python_command(BOOTSTRAP_PROBE))
        return subprocess.run([*self.ssh(), command], capture_output=True, text=True)

    def repair_bootstrap(self, userdata: bytes, helpers: dict[str, str]) -> None:
        payload = USERDATA_PAYLOAD_RE.search(userdata)
        if not payload:
            raise RuntimeError("The instance's user data holds no Windows bootstrap; recreate the workspace")
        config = json.loads(gzip.decompress(base64.b64decode(payload[1])))
        config["files"].update({self._helper_path(name): content for name, content in helpers.items()})
        script = ROOT + "/bootstrap.ps1"
        self.python(INSTALL_FILES, input=json.dumps(
            {ROOT + "/bootstrap.json": json.dumps(config), script: config["bootstrap"]}))
        self.remote([*POWERSHELL, "-File", script])

    def active_jobs(self, *, include_finishing: bool = True) -> list[str]:
        filters = [] if include_finishing else ["--unfinished"]
        return json.loads(self.python(LIST_JOBS, self._helper_path("workspace-job"), *filters,
                                      capture_output=True).stdout)

    def start_job(self, job: str, *, directory: str, timeout: int, command: list[str]) -> None:
        self.remote([*self.helper("workspace-job"), "start", job], input=json.dumps(
            {"directory": directory, "timeout": timeout, "command": command}))

    def git_credential_helper(self) -> str:
        return f"!{ROOT}/python/python.exe {self._helper_path('workspace-github-credential')}"

    def has_unity_cli(self) -> bool:
        return self._python_succeeds("import shutil, sys; sys.exit(not shutil.which('unity'))")

    def unity(self, args: list[str], *, extra_env: tuple[str, ...] = (), runtime_max_sec: int = 180,
              **kwargs) -> subprocess.CompletedProcess:
        request = json.dumps({"args": args, "env": [*UNITY_FILE_STORE_ENV, *extra_env], "timeout": runtime_max_sec})
        command = self.command_line(self.python_command(RUN_UNITY))
        return subprocess.run(self.ssh() + [command], input=request, text=True, **kwargs)

    def clear_unity_session(self) -> None:
        self._powershell(CLEAR_UNITY_SESSION)

    def install_packages(self, packages: list[str]) -> None:
        # Without --ignore-package-exit-codes a package that asks for a reboot counts as failed. The
        # builder is stopped before its snapshot, which completes such an installation.
        self._powershell(INSTALL_CHOCOLATEY + "& \"$env:ProgramData\\chocolatey\\bin\\choco.exe\" install -y "
                         "--no-progress --ignore-package-exit-codes " + " ".join(packages))

    def run_setup_script(self, text: str) -> None:
        self._powershell(text)

    def run_image_command(self, command: str) -> None:
        self._powershell(command)

    def sanitize_for_image(self) -> None:
        self._powershell(SANITIZE)
