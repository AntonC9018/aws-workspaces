"""Guest operating system interface: everything the controller does inside a worker."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess

from coder_workspace.providers.base import Instance

UNITY_FILE_STORE_ENV = ("UNITY_INSECURE_STORAGE=1", "UNITY_NO_AUTH_BROKER=1")
BOOT_LEASE_SECONDS = 600
# Workers reach the controller's Coder server through this forwarded port.
BRIDGE_PORT = 7080


def run(args, **kwargs):
    return subprocess.run(args, check=True, text=True, **kwargs)


class Guest:
    """One worker's operating system, reached over the controller's private SSH key."""
    name: str
    user: str
    home: str
    # (template file name, installed helper name)
    helpers: tuple[tuple[str, str], ...]
    # None keeps the provider's default size.
    default_instance_type: str | None = None
    unsupported_instance_types: frozenset[str] = frozenset()
    min_disk_gb = 0
    # First boot and bootstrap must finish inside these allowances.
    connect_timeout = 240
    boot_allowance = 900
    # Whether a Unity CLI session saved on one worker can be replayed on another.
    can_copy_unity_session: bool
    unity_license_files: tuple[str, ...]

    def __init__(self, machine: Instance, ssh_options: list[str]):
        self.machine = machine
        self.ssh_options = ssh_options

    @property
    def projects_dir(self) -> str:
        return self.home + "/projects"

    @property
    def jobs_dir(self) -> str:
        return self.home + "/.local/state/coder-jobs"

    @property
    def transfers_dir(self) -> str:
        return self.home + "/.cache/coder-transfers"

    # Transport

    @property
    def ssh_target(self) -> str:
        if not self.machine.public_ip:
            raise RuntimeError(f"Workspace {self.machine.name} has no public IP address yet")
        return f"{self.user}@{self.machine.public_ip}"

    def ssh(self) -> list[str]:
        return [*self.ssh_options, self.ssh_target]

    def command_line(self, argv: list[str]) -> str:
        """Encode an argument vector for the worker's SSH shell."""
        raise NotImplementedError

    def remote(self, argv: list[str], **kwargs) -> subprocess.CompletedProcess:
        return run(self.ssh() + [self.command_line(argv)], **kwargs)

    def python_command(self, source: str, *args: str) -> list[str]:
        raise NotImplementedError

    def python(self, source: str, *args: str, **kwargs) -> subprocess.CompletedProcess:
        return self.remote(self.python_command(source, *args), **kwargs)

    def upload(self, source: Path, target: str) -> None:
        """Copy the contents of a local directory into an existing worker directory."""
        raise NotImplementedError

    def download(self, source: str, target: Path) -> None:
        """Copy the contents of a worker directory into an existing local directory."""
        raise NotImplementedError

    def has_directory(self, path: str) -> bool:
        raise NotImplementedError

    def read_text(self, path: str) -> str:
        return self.python("import pathlib, sys; sys.stdout.write(pathlib.Path(sys.argv[1]).read_text())",
                           path, capture_output=True).stdout

    def create_transfer_stage(self) -> str:
        return self.python(
            "import os, pathlib, sys, tempfile; os.umask(0o077); base = pathlib.Path(sys.argv[1]); "
            "base.mkdir(parents=True, exist_ok=True); "
            "print(pathlib.Path(tempfile.mkdtemp(prefix='input-', dir=base)).as_posix())",
            self.transfers_dir, capture_output=True).stdout.strip()

    def release_bridge_port(self) -> None:
        """End SSH sessions that still hold the bridge's forwarded port."""
        raise NotImplementedError

    # Installed helpers

    def helper(self, name: str) -> list[str]:
        """Command prefix that runs an installed helper such as workspace-job."""
        raise NotImplementedError

    def lease(self, args: list[str], **kwargs) -> subprocess.CompletedProcess:
        raise NotImplementedError

    def transfer(self, action: str, argument: str) -> str:
        return self.remote([*self.helper("workspace-transfer"), action, argument], capture_output=True).stdout

    def helpers_installed(self) -> bool:
        raise NotImplementedError

    def install_helpers(self, helpers: dict[str, str]) -> None:
        raise NotImplementedError

    def bootstrap_finished(self) -> subprocess.CompletedProcess:
        """Exit 0 once first-boot setup ended, successfully or not; repair_bootstrap handles failures."""
        raise NotImplementedError

    def repair_bootstrap(self, userdata: bytes, helpers: dict[str, str]) -> None:
        """Reapply the instance's declarative bootstrap with the controller's current helpers."""
        raise NotImplementedError

    # Jobs

    def active_jobs(self, *, include_finishing: bool = True) -> list[str]:
        """IDs of registered jobs that are starting or running."""
        raise NotImplementedError

    def start_job(self, job: str, *, directory: str, timeout: int, command: list[str]) -> None:
        raise NotImplementedError

    def extend_job(self, job: str, timeout: int) -> None:
        self.remote([*self.helper("workspace-job"), "extend", job, str(timeout)])

    # Credentials

    def git_credential_helper(self) -> str:
        """Value for Git's credential.helper that runs the installed GitHub helper."""
        raise NotImplementedError

    def install_github_credential(self, helper_source: str, repo: str, credential: dict) -> None:
        self.install_helpers({"workspace-github-credential": helper_source})
        self.python(STORE_GITHUB_CREDENTIAL, input=json.dumps({
            "repo": repo, "credential": credential, "helper": self.git_credential_helper()}))

    # Unity

    def has_unity_cli(self) -> bool:
        raise NotImplementedError

    def unity(self, args: list[str], *, extra_env: tuple[str, ...] = (), runtime_max_sec: int = 180,
              **kwargs) -> subprocess.CompletedProcess:
        """Run Unity CLI against its plain-file credential store; does not raise unless check=True."""
        raise NotImplementedError

    def clear_unity_session(self) -> None:
        raise NotImplementedError

    def install_unity_license(self, data: bytes) -> None:
        source = """
import os, pathlib, sys
os.umask(0o077)
data = sys.stdin.buffer.read()
for name in sys.argv[1:]:
    target = pathlib.Path(name)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    target.write_bytes(data)
    target.chmod(0o600)
"""
        command = self.command_line(self.python_command(source, *self.unity_license_files))
        subprocess.run(self.ssh() + [command], input=data, check=True)

    # Image baking

    def install_packages(self, packages: list[str]) -> None:
        raise NotImplementedError

    def run_setup_script(self, text: str) -> None:
        raise NotImplementedError

    def run_image_command(self, command: str) -> None:
        raise NotImplementedError

    def sanitize_for_image(self) -> None:
        """Remove builder identity, leases, credentials and logs before snapshotting."""
        raise NotImplementedError


STORE_GITHUB_CREDENTIAL = """
import hashlib, json, os, pathlib, subprocess, sys
os.umask(0o077)
value = json.load(sys.stdin)
directory = pathlib.Path.home() / ".config/coder-github"
directory.mkdir(parents=True, exist_ok=True, mode=0o700)
directory.chmod(0o700)
path = directory / (hashlib.sha256(value["repo"].lower().encode()).hexdigest() + ".json")
path.write_text(json.dumps(value["credential"]))
path.chmod(0o600)
key = "credential.https://github.com."
subprocess.run(["git", "config", "--global", "--replace-all", key + "helper", ""], check=True)
subprocess.run(["git", "config", "--global", "--add", key + "helper", value["helper"]], check=True)
subprocess.run(["git", "config", "--global", key + "useHttpPath", "true"], check=True)
"""
