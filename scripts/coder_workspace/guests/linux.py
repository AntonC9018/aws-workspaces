"""Ubuntu workers: systemd jobs, cloud-init bootstrap and rsync transfers."""
from __future__ import annotations

import gzip
import json
from pathlib import Path
import shlex
import subprocess

from coder_workspace.guests.base import BRIDGE_PORT, Guest, UNITY_FILE_STORE_ENV, run

BOOT_LEASE_UNIT = (
    "[Unit]\n"
    "Description=Grant startup workspace lease before lease timer ticks\n"
    "Before=coder-lease.timer\n"
    "[Service]\n"
    "Type=oneshot\n"
    "ExecStart=/usr/local/bin/workspace-lease hold 600 --owner boot\n"
    "[Install]\n"
    "WantedBy=multi-user.target\n"
)
NEEDRESTART_CONF = (
    "# Keep apt/needrestart from restarting detached Coder jobs or dropping active Coder sessions.\n"
    "$nrconf{override_rc}{qr(^coder-job-)} = 0;\n"
    "$nrconf{override_rc}{qr(^coder-workspace(\\.service)?$)} = 0;\n"
)
CLOUD_INIT_READY_PROBE = (
    "test -f /var/lib/cloud/instance/boot-finished "
    "|| (command -v cloud-init >/dev/null && cloud-init status 2>/dev/null "
    "| grep -Eq 'status: (done|error|degraded|disabled)')"
)
RELEASE_PORT = r'''
import os, re, signal, subprocess, sys
listeners = subprocess.run(["ss", "-Hltnp", f"sport = :{sys.argv[1]}"],
                           check=True, capture_output=True, text=True).stdout
for pid in set(re.findall(r'"sshd[^"]*",pid=(\d+)', listeners)):
    os.kill(int(pid), signal.SIGTERM)
'''
INSTALL_HELPERS = r'''
import json, os, pathlib, sys
payload = json.load(sys.stdin)
for target, content in payload["helpers"].items():
    dest = pathlib.Path("/usr/local/bin") / target
    temp = dest.with_suffix(".tmp")
    temp.write_text(content)
    temp.chmod(0o755)
    os.replace(temp, dest)
per_boot = pathlib.Path("/var/lib/cloud/scripts/per-boot/coder-lease")
if per_boot.is_file():
    original = per_boot.read_text()
    patched = original.replace("/usr/local/bin/workspace-lease hold 600\n",
                               "/usr/local/bin/workspace-lease hold 600 --owner boot\n")
    if patched != original:
        temp = per_boot.with_suffix(".tmp")
        temp.write_text(patched)
        temp.chmod(0o755)
        os.replace(temp, per_boot)
nr_path = pathlib.Path("/etc/needrestart/conf.d/90-coder-workspace.conf")
nr_path.parent.mkdir(parents=True, exist_ok=True)
temp = nr_path.with_suffix(".tmp")
temp.write_text(payload["needrestart_conf"])
temp.chmod(0o644)
os.replace(temp, nr_path)
'''
REPAIR_BOOTSTRAP = r'''
import json, os, pathlib, pwd, grp, subprocess, sys
payload = json.load(sys.stdin)
config = payload["config"]
helpers = payload["helpers"]
boot_unit = payload["boot_unit"]
needrestart_conf = payload["needrestart_conf"]
user = pwd.getpwnam("ubuntu")
os.chown(user.pw_dir, user.pw_uid, user.pw_gid)
for target, content in helpers.items():
    dest = pathlib.Path("/usr/local/bin") / target
    temp = dest.with_suffix(".tmp")
    temp.write_text(content)
    temp.chmod(0o755)
    os.replace(temp, dest)
helper_paths = {str(pathlib.Path("/usr/local/bin") / target) for target in helpers}
for item in config["write_files"]:
    path = pathlib.Path(item["path"])
    if str(path) in helper_paths:
        continue
    content = item["content"]
    if str(path) == "/var/lib/cloud/scripts/per-boot/coder-lease":
        content = content.replace("/usr/local/bin/workspace-lease hold 600\n",
                                  "/usr/local/bin/workspace-lease hold 600 --owner boot\n")
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(content)
    temp.chmod(int(item.get("permissions", "0644"), 8))
    if "owner" in item:
        owner_user, owner_group = item["owner"].split(":")
        os.chown(temp, pwd.getpwnam(owner_user).pw_uid, grp.getgrnam(owner_group).gr_gid)
    os.replace(temp, path)
boot_unit_path = pathlib.Path("/etc/systemd/system/coder-lease-boot.service")
temp = boot_unit_path.with_suffix(".tmp")
temp.write_text(boot_unit)
temp.chmod(0o644)
os.replace(temp, boot_unit_path)
nr_path = pathlib.Path("/etc/needrestart/conf.d/90-coder-workspace.conf")
nr_path.parent.mkdir(parents=True, exist_ok=True)
temp = nr_path.with_suffix(".tmp")
temp.write_text(needrestart_conf)
temp.chmod(0o644)
os.replace(temp, nr_path)
for command in config["runcmd"]:
    if command.strip() == "/usr/local/bin/workspace-lease hold 600":
        command = "/usr/local/bin/workspace-lease hold 600 --owner boot"
    subprocess.run(command, shell=True, check=True)
subprocess.run(["systemctl", "daemon-reload"], check=True)
subprocess.run(["systemctl", "enable", "coder-lease-boot.service"], check=True)
'''
SANITIZE = (
    "set -e; "
    "sudo systemctl disable --now coder-workspace.service coder-lease-boot.service coder-lease.timer "
    "apt-daily.timer apt-daily-upgrade.timer || true; "
    "sudo rm -rf /etc/systemd/system/coder-workspace.service /etc/systemd/system/coder-lease-boot.service "
    "/etc/systemd/system/coder-lease.service /etc/systemd/system/coder-lease.timer "
    "/var/lib/cloud/scripts/per-boot/coder-lease "
    "/opt/coder-agent.sh /var/lib/coder-workspace/lease.json /var/lib/coder-workspace/lease.lock "
    "/home/ubuntu/.config/coder-github /home/ubuntu/.config/unity* /home/ubuntu/.local/share/unity* "
    "/home/ubuntu/.config/Unity /home/ubuntu/.local/share/Unity /home/ubuntu/.unity "
    "/home/ubuntu/.local/share/UnityAuthBroker /root/.local/share/UnityAuthBroker "
    "/root/.config/unity* /root/.local/share/unity* /root/.config/Unity /root/.local/share/Unity "
    "/root/.unity /root/.cache /root/.bash_history /home/ubuntu/.bash_history "
    "/home/ubuntu/.ssh/authorized_keys /root/.ssh/authorized_keys /etc/ssh/ssh_host_* "
    "/home/ubuntu/.local/state/coder-jobs /home/ubuntu/.cache/coder-transfers "
    "/home/ubuntu/projects/snapshots /tmp/coder-bake-* /tmp/unity-* /var/tmp/*; "
    # Setup runs as root with HOME preserved, so it can leave root-owned dirs in ~ubuntu.
    "sudo chown -R ubuntu:ubuntu /home/ubuntu; "
    "sudo apt-get -o DPkg::Lock::Timeout=120 clean || true; "
    "sudo rm -rf /var/lib/apt/lists/*; "
    "sudo journalctl --rotate --vacuum-time=1s || true; "
    "sudo truncate -s 0 /var/log/auth.log /var/log/syslog 2>/dev/null || true; "
    "sudo cloud-init clean --logs --machine-id; "
    "sync"
)


class LinuxGuest(Guest):
    name = "linux"
    user = "ubuntu"
    home = "/home/ubuntu"
    helpers = (
        ("workspace_lease.py", "workspace-lease"),
        ("workspace_job.py", "workspace-job"),
        ("workspace_transfer.py", "workspace-transfer"),
        ("github_credential.py", "workspace-github-credential"),
    )
    can_copy_unity_session = True
    unity_license_files = (
        home + "/.local/share/unity3d/Unity/Unity_lic.ulf",
        home + "/.config/unity3d/Unity/Unity_lic.ulf",
    )

    def command_line(self, argv: list[str]) -> str:
        return shlex.join(argv)

    def python_command(self, source: str, *args: str) -> list[str]:
        return ["python3", "-c", source, *args]

    def _shell_succeeds(self, script: str) -> bool:
        return subprocess.run(self.ssh() + [script], capture_output=True).returncode == 0

    def _rsync(self, source: str, target: str) -> None:
        run(["rsync", "-azs", "-e", shlex.join(self.ssh_options), source + "/", target + "/"])

    def upload(self, source: Path, target: str) -> None:
        self._rsync(str(source), f"{self.ssh_target}:{target}")

    def download(self, source: str, target: Path) -> None:
        self._rsync(f"{self.ssh_target}:{source}", str(target))

    def has_directory(self, path: str) -> bool:
        return self._shell_succeeds("test -d " + shlex.quote(path))

    def release_bridge_port(self) -> None:
        self.remote(["sudo", *self.python_command(RELEASE_PORT, str(BRIDGE_PORT))])

    def helper(self, name: str) -> list[str]:
        return ["/usr/local/bin/" + name]

    def lease(self, args: list[str], **kwargs) -> subprocess.CompletedProcess:
        return self.remote(["sudo", *self.helper("workspace-lease"), *args], **kwargs)

    def helpers_installed(self) -> bool:
        return self._shell_succeeds("test -x /usr/local/bin/workspace-transfer")

    def install_helpers(self, helpers: dict[str, str]) -> None:
        self.remote(["sudo", *self.python_command(INSTALL_HELPERS)],
                    input=json.dumps({"helpers": helpers, "needrestart_conf": NEEDRESTART_CONF}))

    def bootstrap_finished(self) -> subprocess.CompletedProcess:
        return subprocess.run([*self.ssh(), CLOUD_INIT_READY_PROBE], capture_output=True, text=True)

    def repair_bootstrap(self, userdata: bytes, helpers: dict[str, str]) -> None:
        if userdata.startswith(b"\x1f\x8b"):
            userdata = gzip.decompress(userdata)
        config = json.loads(userdata.decode().split("\n", 1)[1])
        self.remote(["sudo", *self.python_command(REPAIR_BOOTSTRAP)], input=json.dumps({
            "config": config, "helpers": helpers,
            "boot_unit": BOOT_LEASE_UNIT, "needrestart_conf": NEEDRESTART_CONF,
        }))

    def active_jobs(self, *, include_finishing: bool = True) -> list[str]:
        states = "activating,running,deactivating" if include_finishing else "activating,running"
        active = self.remote(["systemctl", "list-units", f"--state={states}", "--no-legend",
                              "coder-job-*.service"], capture_output=True)
        return [line.split()[0].removesuffix(".service") for line in active.stdout.splitlines() if line.strip()]

    def start_job(self, job: str, *, directory: str, timeout: int, command: list[str]) -> None:
        self.remote(["sudo", "systemd-run", "--unit", job, "--uid", self.user, "--gid", self.user,
                     "--property", "WorkingDirectory=" + directory,
                     "--property", f"ExecStopPost=/usr/local/bin/workspace-job finalize {job}",
                     *self.helper("workspace-job"), "run", job, str(timeout), *command])

    def git_credential_helper(self) -> str:
        return "/usr/local/bin/workspace-github-credential"

    def has_unity_cli(self) -> bool:
        return self._shell_succeeds("command -v unity >/dev/null")

    def unity(self, args: list[str], *, extra_env: tuple[str, ...] = (), runtime_max_sec: int = 180,
              **kwargs) -> subprocess.CompletedProcess:
        """Run Unity CLI under systemd with ~@keyring (EPERM) so it uses the plain-file store.

        Unity CLI 1.x prefers the RAM-only kernel keyring whenever @keyring syscalls succeed, even
        with --insecure-storage. Blocking them matches standard container seccomp profiles.
        """
        env_props = " ".join(
            f"-p {shlex.quote('Environment=' + item)}" for item in (*UNITY_FILE_STORE_ENV, *extra_env)
        )
        command = (
            'UNITY_BIN=$(command -v unity) && '
            'exec sudo systemd-run --quiet --collect --uid="$(id -u)" --gid="$(id -g)" --pipe --wait '
            f'-p UMask=0077 -p RuntimeMaxSec={int(runtime_max_sec)} '
            "-p SystemCallErrorNumber=EPERM -p 'SystemCallFilter=~@keyring' "
            f'-p "Environment=HOME=$HOME" {env_props} '
            f'"$UNITY_BIN" {shlex.join(args)}'
        )
        return subprocess.run(self.ssh() + [command], text=True, **kwargs)

    def clear_unity_session(self) -> None:
        self.remote(["bash", "-c",
                     "rm -rf ~/.config/unity* ~/.local/share/unity* ~/.config/Unity ~/.local/share/Unity ~/.unity "
                     "~/.local/share/UnityAuthBroker"])

    def install_packages(self, packages: list[str]) -> None:
        apt = ["sudo", "env", "DEBIAN_FRONTEND=noninteractive", "apt-get", "-o", "DPkg::Lock::Timeout=120"]
        self.remote([*apt, "update", "-qq"])
        self.remote([*apt, "install", "-y", "--no-install-recommends", *packages])

    def run_setup_script(self, text: str) -> None:
        path = "/tmp/coder-bake-setup.sh"
        self.remote(["sudo", "tee", path], input=text, stdout=subprocess.DEVNULL)
        self.remote(["sudo", "chmod", "0755", path])
        self.remote(["sudo", "-E", "bash", path])
        self.remote(["sudo", "rm", "-f", path])

    def run_image_command(self, command: str) -> None:
        self.remote(["sudo", "-E", "bash", "-lc", command])

    def sanitize_for_image(self) -> None:
        self.remote(["bash", "-c", SANITIZE])
