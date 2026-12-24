"""Provider-agnostic Coder workspace controller with bounded leases and automatic cleanup."""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import importlib.util
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from coder_workspace import images as image_specs
from coder_workspace import unity
from coder_workspace.guests import GUESTS, Guest
from coder_workspace.guests.base import BRIDGE_PORT
from coder_workspace.providers import AwsProvider, Instance, OciProvider, Provider
from coder_workspace.providers import oci as oci_provider
from coder_workspace.settings import load as load_settings

STATE = Path.home() / ".local/state/coder-workspaces"
CONFIG = Path.home() / ".config/coderv2"
GC_INTERVAL_SECONDS = 300
BUILD_TIMEOUT_SECONDS = 420
# Read-only and teardown actions stay available for a disabled OCI provider so leftovers can be removed.
OCI_CLEANUP_ACTIONS = frozenset({"list", "status", "links", "stop", "keep", "delete", "gc",
                                 "images", "delete-image", "teardown-network"})


def run(args, **kwargs):
    return subprocess.run(args, check=True, text=True, **kwargs)


def api(path, payload=None):
    url = (CONFIG / "url").read_text().strip()
    token = (CONFIG / "session").read_text().strip()
    request = urllib.request.Request(
        url + "/api/v2/" + path,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Coder-Session-Token": token, "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except urllib.error.URLError as error:
        if isinstance(error.reason, ConnectionRefusedError) or "Connection refused" in str(error):
            raise RuntimeError("Local Coder server is not running; start it with: coder-trial start") from error
        raise


def current_ipv4_cidr() -> str:
    with urllib.request.urlopen("https://checkip.amazonaws.com", timeout=15) as response:
        address = str(ipaddress.IPv4Address(response.read().decode().strip()))
    return address + "/32"


def key_path() -> Path:
    return STATE / "id_ed25519"


def bridge_unit(instance_id: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.@-]", "-", instance_id)
    if len(safe) > 64:
        safe = safe[-48:]
    return "coder-bridge-" + safe


def notify(summary: str, body: str) -> None:
    try:
        subprocess.run(["notify-send", "--app-name=Coder workspaces", summary, body],
                       check=False, timeout=5, capture_output=True)
    except (OSError, subprocess.TimeoutExpired):
        pass


def make_provider(name: str, settings: dict, *, bootstrap: bool = False) -> Provider:
    if name == "aws":
        return AwsProvider(settings, bootstrap=bootstrap)
    if name == "oci":
        return OciProvider(settings, state_dir=STATE)
    raise ValueError(f"Unknown provider: {name}")


def publish(provider: Provider, settings: dict, *, refresh_guard: bool = True) -> None:
    if refresh_guard:
        provider.setup(bootstrap=True)
    else:
        provider.assert_guard()
    key = key_path()
    if not key.exists():
        run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)])
    ssh_cidr = current_ipv4_cidr()
    identity = run(["git", "var", "GIT_AUTHOR_IDENT"], capture_output=True).stdout
    agent_name, rest = identity.split(" <", 1)
    agent_email = rest.split(">", 1)[0]
    template_dir = STATE / ("template" if provider.name == "aws" else f"template-{provider.name}")
    template_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    template_dir.chmod(0o700)
    source_root = Path(os.environ[provider.template_env_var])
    for source in source_root.iterdir():
        target = template_dir / source.name
        shutil.copyfile(source, target)
        target.chmod(0o600)
    var_file = STATE / ("variables.json" if provider.name == "aws" else f"variables-{provider.name}.json")
    variables = provider.publish_variables(
        ssh_public_key=key.with_suffix(".pub").read_text(),
        ssh_cidr=ssh_cidr,
        agent_name=agent_name,
        agent_email=agent_email,
    )
    var_file.write_text(json.dumps(variables))
    var_file.chmod(0o600)
    run(["coder", "templates", "push", provider.template_name, "--directory", str(template_dir),
         "--variables-file", str(var_file), "--yes"])
    run(["coder", "templates", "edit", provider.template_name, "--default-ttl", "0h", "--yes",
         "--display-name", provider.display_name, "--description", provider.template_description])


def transition(name: str, action: str, parameters: dict | None = None) -> None:
    workspace = api("users/me/workspace/" + name)
    template = api("templates/" + workspace["template_id"])
    payload = {"transition": action, "template_version_id": template["active_version_id"]}
    if parameters is not None:
        payload["rich_parameter_values"] = [{"name": k, "value": v} for k, v in parameters.items()]
    wait_for_build(api("workspaces/" + workspace["id"] + "/builds", payload), action)


def wait_for_build(build: dict, action: str) -> None:
    deadline = time.monotonic() + BUILD_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        job = api("workspacebuilds/" + build["id"])["job"]
        if job["status"] == "succeeded":
            return
        if job["status"] in ("failed", "canceled"):
            raise RuntimeError(f"Coder {action} failed: {job.get('error') or 'inspect dashboard build logs'}")
        time.sleep(2)
    raise RuntimeError(f"Coder {action} did not finish within {BUILD_TIMEOUT_SECONDS} seconds; inspect dashboard")


def save_build_log(build: dict, path: Path) -> list[str]:
    lines = [entry["output"] for entry in api("workspacebuilds/" + build["id"] + "/logs") if entry["output"]]
    path.write_text("\n".join(lines) + "\n")
    return lines


def upgrade(provider: Provider, name: str) -> None:
    """Apply the active template to a stopped worker without starting it."""
    owner = api("users/me")["id"]
    machine = provider.find_instance(name, owner)
    if machine.state != "stopped":
        raise RuntimeError("Stop the workspace before upgrading its template")
    workspace = api("users/me/workspace/" + name)
    if workspace["latest_build"]["job"]["status"] not in ("succeeded", "failed", "canceled"):
        raise RuntimeError("Wait for the current workspace build before upgrading")
    transition(name, "stop")
    print(f"{name}: active template applied; workspace remains stopped")


def renew(provider: Provider, machine: Instance, seconds: int, *, preserve: bool = True) -> None:
    provider.assert_guard(instance_type=machine.tags.get("InstanceSize") or None)
    deadline = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=seconds + 60)
    if preserve:
        latest = provider.get_instance(machine.id)
        existing = latest.lease_expires_at
        if existing is not None:
            deadline = max(deadline, existing)
    provider.set_tags(machine, {"LeaseExpiresAt": deadline.isoformat(), "StoppedSince": ""})


def known_hosts_path(instance_id: str) -> Path:
    directory = STATE / "known_hosts.d"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    return directory / (re.sub(r"[^A-Za-z0-9_.-]", "_", instance_id) + ".hosts")


def guest_for(machine: Instance) -> Guest:
    safe_id = re.sub(r"[^A-Za-z0-9_.-]", "_", machine.id)
    return GUESTS[machine.guest_os](machine, [
        "ssh", "-i", str(key_path()), "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
        "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3", "-o", "ForwardAgent=no",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", f"HostKeyAlias={safe_id}",
        "-o", f"UserKnownHostsFile={known_hosts_path(machine.id)}",
    ])


DEFAULT_LEASE_SECONDS = 300


def load_worker_helpers(provider: Provider, guest: Guest) -> dict[str, str]:
    """Current helper sources for a guest, keyed by installed name."""
    template_dir = os.environ.get(provider.template_env_var)
    if template_dir:
        root = Path(template_dir)
        helpers = {target: (root / filename).read_text() for filename, target in guest.helpers
                   if (root / filename).is_file()}
        if helpers:
            return helpers
    repo_root = Path(__file__).resolve().parents[2]
    sources = {filename: repo_root / "assets/coder" / filename for filename, _ in guest.helpers}
    sources["workspace_transfer.py"] = Path(__file__).resolve().parent / "transfer.py"
    return {target: sources[filename].read_text() for filename, target in guest.helpers
            if sources[filename].is_file()}


def install_worker_helpers(provider: Provider, machine: Instance) -> bool:
    guest = guest_for(machine)
    helpers = load_worker_helpers(provider, guest)
    if not helpers:
        return False
    guest.install_helpers(helpers)
    return True


def guest_lease(provider: Provider, machine: Instance, lease_args: list[str],
                *, capture_json: bool = False) -> dict | None:
    guest = guest_for(machine)
    args = [*lease_args, "--json"] if capture_json else lease_args
    try:
        res = guest.lease(args, capture_output=True)
    except subprocess.CalledProcessError as error:
        if error.returncode == 2 and install_worker_helpers(provider, machine):
            res = guest.lease(args, capture_output=True)
        else:
            raise
    if not capture_json:
        return None
    raw = getattr(res, "stdout", None)
    if isinstance(raw, str) and raw.strip().startswith("{"):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    return None


def acquire_lease(provider: Provider, machine: Instance, seconds: int, *, owner: str) -> None:
    renew(provider, machine, seconds, preserve=True)
    guest_lease(provider, machine, ["hold", str(seconds), "--owner", owner])


def sync_cloud_lease_from_guest(provider: Provider, machine: Instance, remaining: float) -> None:
    """Shorten or preserve the cloud deadline from guest state without letting the guest extend it."""
    provider.assert_guard(instance_type=machine.tags.get("InstanceSize") or None)
    now = dt.datetime.now(dt.timezone.utc)
    floor = now + dt.timedelta(seconds=DEFAULT_LEASE_SECONDS + 60)
    desired = now + dt.timedelta(seconds=max(DEFAULT_LEASE_SECONDS, math.ceil(remaining)) + 60)
    latest = provider.get_instance(machine.id)
    existing = latest.lease_expires_at if isinstance(latest, Instance) else None
    cap = max(existing, floor) if existing is not None else floor
    deadline = min(cap, desired)
    provider.set_tags(machine, {"LeaseExpiresAt": deadline.isoformat(), "StoppedSince": ""})


def release_lease(provider: Provider, machine: Instance, *, owner: str) -> None:
    state = guest_lease(provider, machine, ["release", "--owner", owner], capture_json=True)
    if isinstance(state, dict) and isinstance(state.get("remaining"), (int, float)):
        sync_cloud_lease_from_guest(provider, machine, float(state["remaining"]))
    else:
        renew(provider, machine, DEFAULT_LEASE_SECONDS, preserve=True)


@contextlib.contextmanager
def scoped_lease(provider: Provider, machine: Instance, seconds: int, owner: str):
    acquire_lease(provider, machine, seconds, owner=owner)
    failed = False
    try:
        yield
    except BaseException:
        failed = True
        raise
    finally:
        try:
            release_lease(provider, machine, owner=owner)
        except Exception as error:
            if not failed:
                print(f"warning: could not release temporary lease {owner} on {machine.name}: {error}",
                      file=sys.stderr)


def repair_bootstrap(provider: Provider, machine: Instance) -> None:
    """Reapply declarative bootstrap after an interrupted first boot and upgrade runtime helpers."""
    guest = guest_for(machine)
    helpers = load_worker_helpers(provider, guest)
    missing = {target for _, target in guest.helpers} - set(helpers)
    if missing:
        raise RuntimeError(f"Could not load runtime helpers for {provider.name} ({', '.join(sorted(missing))}; "
                           f"check {provider.template_env_var})")
    guest.repair_bootstrap(provider.read_userdata(machine), helpers)


def ensure_controller_ssh(provider: Provider, machine: Instance) -> bool:
    try:
        cidr = current_ipv4_cidr()
    except Exception:
        return False
    if provider.ensure_ssh_access(machine, cidr):
        print(f"{machine.name}: updated SSH firewall rule for controller IP {cidr}", flush=True)
        return True
    return False


def bridge_target_ip(instance_id: str) -> str | None:
    res = subprocess.run(
        ["systemctl", "--user", "show", "-p", "Description", "--value", bridge_unit(instance_id)],
        capture_output=True, text=True,
    )
    if res.returncode != 0 or not isinstance(res.stdout, str):
        return None
    parts = res.stdout.strip().split()
    if len(parts) == 4 and parts[0] == "Coder" and parts[1] == "bridge" and parts[2] == instance_id:
        return parts[3]
    return None


def bridge_matches_ip(machine: Instance) -> bool:
    return bool(machine.public_ip) and bridge_target_ip(machine.id) == machine.public_ip


def start_bridge(machine: Instance) -> None:
    guest = guest_for(machine)
    unit = bridge_unit(machine.id)
    subprocess.run(["systemctl", "--user", "stop", unit], capture_output=True)
    run(["systemd-run", "--user", "--quiet", "--collect", "--unit", unit,
         "--description", f"Coder bridge {machine.id} {machine.public_ip}",
         "--property", "Restart=on-failure", "--property", "RestartSec=5",
         *guest.ssh_options, "-NT", "-o", "ExitOnForwardFailure=yes", "-R",
         f"127.0.0.1:{BRIDGE_PORT}:127.0.0.1:{BRIDGE_PORT}", guest.ssh_target])


def reconnect_bridge(provider: Provider, machine: Instance) -> None:
    """Restore a dropped or stale-IP SSH bridge without touching leases or running bootstrap repair."""
    ip_updated = ensure_controller_ssh(provider, machine)
    state = bridge_state({"instance": machine.id})
    if state in ("active", "activating") and not ip_updated and bridge_matches_ip(machine):
        if state == "activating":
            # A session orphaned by a controller reboot keeps the port, so every restart would fail.
            guest_for(machine).release_bridge_port()
        return
    start_bridge(machine)


def connect(provider: Provider, name: str, *, wait_timeout: int | None = None,
            restart_bridge: bool = True) -> Instance:
    owner = api("users/me")["id"]
    machine = provider.find_instance(name, owner)
    if machine.state != "running":
        raise RuntimeError(f"Workspace is {machine.state}; use coder-{provider.name} resume first")
    guest = guest_for(machine)
    if wait_timeout is None:
        wait_timeout = guest.connect_timeout
    ip_updated = ensure_controller_ssh(provider, machine)
    unit = bridge_unit(machine.id)
    if (restart_bridge or ip_updated or bridge_state({"instance": machine.id}) == "inactive"
            or not bridge_matches_ip(machine)):
        start_bridge(machine)
    deadline = time.monotonic() + wait_timeout
    last_probe = ""
    for attempt in range(max(1, math.ceil(wait_timeout / 3) + 1)):
        if attempt > 0 and time.monotonic() >= deadline:
            break
        ready = guest.bootstrap_finished()
        if ready.returncode == 0:
            if guest.active_jobs():
                if machine.stopped_since is not None:
                    provider.set_tags(machine, {"StoppedSince": ""})
                remember_bridge(name, machine)
                print(f"{name}: bridge restored; preserving the active job without bootstrap changes")
                return machine
            repair_bootstrap(provider, machine)
            release_lease(provider, machine, owner="boot")
            remember_bridge(name, machine)
            print(f"{name}: private Coder bridge ready; default idle lease is five minutes")
            return machine
        detail = (ready.stderr or ready.stdout or "").strip().splitlines()
        last_probe = f"exit {ready.returncode}" + (f": {detail[-1]}" if detail else "")
        if attempt % 3 == 2:
            state = provider.get_instance(machine.id).state
            if state != "running":
                subprocess.run(["systemctl", "--user", "stop", unit], capture_output=True)
                raise RuntimeError("Workspace stopped while reconnecting; resume it before retrying")
        if time.monotonic() >= deadline:
            break
        time.sleep(min(3, max(0.0, deadline - time.monotonic())))
    raise RuntimeError(f"SSH/bootstrap did not become ready within its bounded startup allowance ({last_probe})")


def save_bridge_records(updates: dict, *, remove: list[str] | None = None) -> None:
    path = STATE / "dashboard-builds.json"
    with (STATE / "dashboard-builds.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        records = json.loads(path.read_text()) if path.exists() else {}
        records.update(updates)
        for key in remove or ():
            records.pop(key, None)
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(records))
        os.replace(temp, path)


def remember_bridge(name: str, machine: Instance) -> None:
    workspace = api("users/me/workspace/" + name)
    save_bridge_records({workspace["id"]: {
        "build": workspace["latest_build"]["id"],
        "instance": machine.id,
        "provider": machine.provider,
        "public_ip": machine.public_ip,
    }})


def should_connect(workspace: dict, previous: dict, bridge_alive: bool = True,
                   templates: tuple[str, ...] = ("aws-private", "oci-private")) -> bool:
    build = workspace["latest_build"]
    return (workspace["template_name"] in templates
            and build["status"] == "running"
            and (previous.get("build") != build["id"] or not bridge_alive))


def thread_origin(settings: dict, thread_id: str | None, thread_url: str | None = None) -> dict[str, str]:
    if not thread_id:
        return {"t3_thread_id": "", "t3_thread_url": ""}
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9:_%.-]{0,239}", thread_id):
        raise RuntimeError("Invalid T3 thread ID (use the app ID from t3_thread_configure, not a provider session ID)")
    if not thread_url:
        home = Path(os.environ.get("T3CODE_HOME", str(Path.home() / ".t3")))
        environment = (home / "userdata/environment-id").read_text().strip()
        if not re.fullmatch(r"[A-Za-z0-9-]+", environment):
            raise RuntimeError("Invalid local T3 environment ID; specify --thread-url explicitly")
        base = settings["thread_base_url"]
        if not base:
            raise RuntimeError("Set thread_base_url or pass --thread-url explicitly")
        thread_url = base + "/" + environment + "/" + urllib.parse.quote(thread_id, safe="")
    parsed = urllib.parse.urlsplit(thread_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or parsed.username or parsed.password:
        raise RuntimeError("Thread link must be an HTTP(S) URL without credentials")
    if len(thread_url) > 256:
        raise RuntimeError("Thread URL exceeds the cloud tag-value limit of 256 characters")
    return {"t3_thread_id": thread_id, "t3_thread_url": thread_url}


def show_links(name: str, settings: dict, filter_hint: str) -> None:
    workspace = api("users/me/workspace/" + name)
    owner = urllib.parse.quote(workspace["owner_name"], safe="")
    url = settings["coder_url"] + "/@" + owner + "/" + urllib.parse.quote(name, safe="")
    print(f"[Open {name} in Coder]({url})", flush=True)
    print(filter_hint, flush=True)


def library(name: str):
    filename = {"transfer": "transfer.py", "github": "github_app.py"}[name]
    source = os.environ.get("CODER_AWS_" + name.upper() + "_LIB",
                            str(Path(__file__).parent / filename))
    spec = importlib.util.spec_from_file_location("workspace_" + name, source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def transfer_library():
    return library("transfer")


def authorize_repository(provider: Provider, name: str, repo: str, *, write: bool = False) -> None:
    github = library("github")
    github.repository(repo)
    owner = api("users/me")["id"]
    machine = provider.find_instance(name, owner)
    if machine.state != "running":
        raise RuntimeError("Resume the worker before authorizing a repository")
    ensure_controller_ssh(provider, machine)
    credential = github.mint(STATE / "github", repo, write=write)
    with scoped_lease(provider, machine, 300, f"op:auth-{uuid.uuid4().hex[:8]}"):
        source = Path(os.environ["CODER_AWS_GITHUB_HELPER"])
        guest_for(machine).install_github_credential(source.read_text(), repo, {
            "token": credential["token"], "expires_at": credential["expires_at"]})
    print(f"{name}: {repo} HTTPS authorization ({'write' if write else 'read-only'}), expires {credential['expires_at']}")


def authorize_unity(provider: Provider, name: str, *, license_path: str | None = None,
                    create_alf: bool = False, alf_out: str | None = None,
                    login: bool = False, return_license: bool = False) -> None:
    """Activate Unity on a worker via Unity CLI Personal login or Enterprise .ulf."""
    owner = api("users/me")["id"]
    machine = provider.find_instance(name, owner)
    if machine.state != "running":
        raise RuntimeError("Resume the worker before configuring Unity licensing")
    ensure_controller_ssh(provider, machine)
    unity_dir = STATE / "unity"
    unity_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    unity_dir.chmod(0o700)
    guest = guest_for(machine)
    with scoped_lease(provider, machine, 600 if login else 300, f"op:unity-{uuid.uuid4().hex[:8]}"):
        if return_license:
            unity.return_license(guest)
        elif create_alf:
            unity.create_activation_request(guest, unity_dir, alf_out)
        elif license_path:
            unity.install_license_file(guest, license_path)
        else:
            unity.activate_personal(guest, unity_dir, login=login)


def list_images_cmd(providers: list[Provider], *, as_json: bool = False) -> None:
    rows = []
    for prov in providers:
        try:
            rows.extend(prov.list_images(include_pending=True))
        except Exception as error:
            print(f"warning: could not query {prov.name} images: {error}", file=sys.stderr)
    if as_json:
        print(json.dumps(rows, indent=2))
        return
    if not rows:
        print("No private baked images.")
        return
    print(f"{'NAME':30} {'PROV':4} {'OS':7} {'ARCH':5} {'DISK':5} {'STATE':12} {'HASH':10} {'ID'}")
    for row in rows:
        disk = f"{row['disk_gb']}G" if row.get("disk_gb") else "-"
        print(f"{row['name']:30} {row['provider']:4} {row.get('os', 'linux'):7} {row['arch']:5} {disk:5} "
              f"{row.get('state', 'available'):12} {row['hash'][:10]:10} {row['id']}")


def minimum_disk_gb(provider: Provider, guest_type: type[Guest]) -> int:
    return max(50 if provider.name == "oci" else 30, guest_type.min_disk_gb)


def check_guest_size(guest_type: type[Guest], instance_type: str) -> None:
    if instance_type in guest_type.unsupported_instance_types:
        raise RuntimeError(f"{instance_type} is too small for {guest_type.name}; "
                           f"use {guest_type.default_instance_type} or larger")


def create_workspace(provider: Provider, name: str, *, guest_os: str, instance_type: str, disk_gb: int,
                     image_id: str = "", keep: bool = False, origin: dict[str, str] | None = None) -> None:
    """Build a workspace from the published template, without waiting for its first boot."""
    if guest_os not in provider.guest_systems:
        raise RuntimeError(f"{provider.name.upper()} workers do not support {guest_os}")
    if guest_os != "linux" and not image_id:
        image_id = provider.base_image_id(provider.image_arch_for_size(instance_type), guest_os)
    parameters = {
        "instance_type": instance_type,
        "disk_gb": str(disk_gb),
        "image_id": image_id,
        "keep_workspace": "true" if keep else "false",
        **(origin or {"t3_thread_id": "", "t3_thread_url": ""}),
        # Templates for a single operating system have no such parameter. The others need it even for
        # the default system, so the choice is recorded explicitly.
        **({"os": guest_os} if len(provider.guest_systems) > 1 else {}),
    }
    # The API builds directly. "coder create" first plans the whole template just to print a preview.
    template = api("organizations/default/templates/" + provider.template_name)
    try:
        build = api("users/me/workspaces", {
            "name": name,
            "template_id": template["id"],
            "automatic_updates": "always",
            "rich_parameter_values": [{"name": key, "value": value} for key, value in parameters.items()],
        })["latest_build"]
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"Coder rejected workspace {name}: {error.read().decode(errors='replace')}") from error
    log = STATE / (name + "-build.log")
    try:
        wait_for_build(build, "create")
    except RuntimeError as error:
        tail = "\n".join(save_build_log(build, log)[-20:])
        raise RuntimeError(f"{error}; see {log}\n{tail}") from error
    save_build_log(build, log)


def bake_image(provider: Provider, settings: dict, *, spec_path: str,
               instance_type: str | None = None, timeout: int = 2400, force: bool = False) -> dict:
    if timeout <= 0:
        raise ValueError("bake-image --timeout must be positive")
    pre = image_specs.load_spec(spec_path)
    guest_type = GUESTS[pre["os"]]
    if guest_type.name not in provider.guest_systems:
        raise RuntimeError(f"{provider.name.upper()} workers do not support {guest_type.name}")
    min_gb = minimum_disk_gb(provider, guest_type)
    spec = image_specs.load_spec(spec_path, default_disk_gb=min_gb,
                                 base_image_key=provider.base_image_key(pre["arch"], guest_type.name))
    disk_gb = max(min_gb, spec["disk_gb"])
    existing = provider.list_images()
    same_name = [img for img in existing if img["name"] == spec["name"] and img.get("arch", spec["arch"]) == spec["arch"]]
    if not force:
        exact = [img for img in same_name if img["hash"] == spec["hash"] and img.get("state", "available") == "available"]
        if exact:
            print(f"Image {spec['name']} ({spec['hash']}) already up to date: {exact[0]['id']}")
            return exact[0]
    size = instance_type or provider.default_builder_type(spec["arch"])
    if provider.name == "oci":
        is_arm_size = size.startswith("a1-")
        if (spec["arch"] == "arm64") != is_arm_size:
            raise RuntimeError(f"Spec arch {spec['arch']} does not match OCI builder size {size}")
    elif spec["arch"] != "amd64":
        raise RuntimeError("AWS template supports amd64 images only")
    check_guest_size(guest_type, size)
    provider.assert_guard(instance_type=size, check_create=True, disk_gb=disk_gb)

    builder = f"bake-{spec['hash'][:8]}-{uuid.uuid4().hex[:4]}"
    owner = api("users/me")["id"]
    failed = True
    with (STATE / (builder + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            print(f"Baking private {provider.name.upper()} image {spec['name']} ({spec['hash']}) on {builder} ({size}, {disk_gb} GiB)...", flush=True)
            create_workspace(provider, builder, guest_os=guest_type.name, instance_type=size, disk_gb=disk_gb)
            machine = connect(provider, builder)
            acquire_lease(provider, machine, timeout + 600, owner="op:bake")
            guest = guest_for(machine)
            if spec["packages"]:
                print(f"Installing {len(spec['packages'])} packages...", flush=True)
                guest.install_packages(spec["packages"])
            if spec["setup_script_text"]:
                print("Running image setup_script...", flush=True)
                guest.run_setup_script(spec["setup_script_text"])
            for cmd in spec["commands"]:
                print(f"Running image command: {cmd}", flush=True)
                guest.run_image_command(cmd)
            guest.sanitize_for_image()
            print("Stopping builder before snapshotting private image...", flush=True)
            transition(builder, "stop")
            subprocess.run(["systemctl", "--user", "stop", bridge_unit(machine.id)], capture_output=True)
            machine = provider.find_instance(builder, owner)
            print("Creating private cloud image (waiting for AVAILABLE)...", flush=True)
            created = provider.create_image(machine, image_name=spec["name"], image_hash=spec["hash"],
                                            arch=spec["arch"], disk_gb=disk_gb)
            print(f"Private {provider.name.upper()} image ready: {created['name']} -> {created['id']}", flush=True)
            for old in same_name:
                if old["id"] != created["id"]:
                    try:
                        provider.delete_image(old["id"])
                        print(f"Removed superseded image {old['id']}", flush=True)
                    except Exception as error:
                        print(f"warning: could not remove old image {old['id']}: {error}", file=sys.stderr)
            failed = False
            return created
        finally:
            print(f"Cleaning up temporary builder {builder}...", flush=True)
            try:
                delete_workspace(provider, builder, force=True, keep_log=failed)
            except Exception as error:
                print(f"warning: builder cleanup failed for {builder}: {error}", file=sys.stderr)


def project_record(name: str, machine: Instance | None = None) -> dict:
    path = STATE / "manifests" / (name + ".json")
    if not path.exists():
        tags = machine.tags if machine else {}
        snapshot = tags.get("SourceSnapshot", "")
        if not re.fullmatch(r"[0-9a-f]{24}", snapshot):
            raise RuntimeError("No source snapshot registered; run sync with a manifest first")
        guest = guest_for(machine)
        root = f"{guest.projects_dir}/snapshots/{snapshot}"
        plan = json.loads(guest.read_text(root + "/manifest.json"))
        if plan["snapshot"] != snapshot:
            raise RuntimeError("Remote source registry does not match its cloud record")
        return {"manifest": plan, "instance_id": machine.id, "projects": {
            p["name"]: root + "/" + transfer_library().relative(p["destination"]) for p in plan["projects"]}}
    record = json.loads(path.read_text())
    if machine and record.get("instance_id", machine.id) != machine.id:
        raise RuntimeError("Local source registry belongs to another instance")
    return record


def sync_projects(provider: Provider, name: str, machine: Instance, manifest: str) -> None:
    lib = transfer_library()
    ensure_controller_ssh(provider, machine)
    guest = guest_for(machine)
    if guest.active_jobs():
        raise RuntimeError("Wait for the running job before syncing another source snapshot")
    if not guest.helpers_installed():
        connect(provider, name)
    with scoped_lease(provider, machine, 900, f"op:sync-{uuid.uuid4().hex[:8]}"):
        with tempfile.TemporaryDirectory(prefix="transfer-", dir=STATE) as temporary:
            inputs = Path(temporary) / "input"
            plan = lib.pack(manifest, inputs)
            print(json.dumps(plan, indent=2), flush=True)
            stage = guest.create_transfer_stage()
            try:
                guest.upload(inputs, stage)
                directories = json.loads(guest.transfer("prepare", stage))
            finally:
                guest.transfer("cleanup", stage)
        records = STATE / "manifests"
        records.mkdir(exist_ok=True)
        temp = records / (name + ".tmp")
        temp.write_text(json.dumps({"manifest": plan, "projects": directories, "instance_id": machine.id}, indent=2))
        os.replace(temp, records / (name + ".json"))
        provider.set_tags(machine, {
            "SourceSnapshot": plan["snapshot"],
            "SourceProjects": str(len(plan["projects"])),
        })
    print("Prepared projects: " + json.dumps(directories), flush=True)


def fetch_projects(provider: Provider, name: str, machine: Instance) -> None:
    record = project_record(name, machine)
    install_worker_helpers(provider, machine)
    guest = guest_for(machine)
    stage = json.loads(guest.transfer("collect", record["manifest"]["snapshot"]))
    target = STATE / "results" / name / (record["manifest"]["snapshot"] + "-" + uuid.uuid4().hex[:8])
    target.mkdir(parents=True)
    guest.download(stage, target)
    transfer_library().restore(target)
    (target / "retrieved.json").write_text(json.dumps({
        "verified": True, "retrieved_at": dt.datetime.now(dt.timezone.utc).isoformat()}))
    guest.transfer("cleanup", stage)
    print(f"Verified project metadata and artifacts retrieved into {target}", flush=True)


def _normalize_job_id(job_id: str | None) -> str | None:
    if not job_id:
        return None
    cleaned = job_id.removesuffix(".service")
    if not re.fullmatch(r"coder-job-[0-9a-f]{1,32}", cleaned):
        raise RuntimeError(f"Invalid job ID: {job_id!r} (expected coder-job-<hex>)")
    return cleaned


def read_job_logs(machine: Instance, *, job_id: str | None = None, lines: int = 80) -> tuple[dict | None, str]:
    job_id = _normalize_job_id(job_id)
    script = r'''
import json, pathlib, sys
job_id = sys.argv[1]
lines = int(sys.argv[2])
base = pathlib.Path.home() / ".local/state/coder-jobs"
if not base.exists():
    print(json.dumps({"record": None, "output": ""}))
    sys.exit(0)
if job_id:
    target = base / job_id
else:
    dirs = [p for p in base.iterdir() if p.is_dir()]
    if not dirs:
        print(json.dumps({"record": None, "output": ""}))
        sys.exit(0)
    target = max(dirs, key=lambda p: (p / "result.json").stat().st_mtime if (p / "result.json").exists() else p.stat().st_mtime)
record_path = target / "result.json"
record = json.loads(record_path.read_text()) if record_path.exists() else {"job": target.name}
log_path = target / "output.log"
output = ""
if log_path.exists():
    raw = log_path.read_text(errors="replace").splitlines()
    output = "\n".join(raw[-lines:]) if lines > 0 else "\n".join(raw)
print(json.dumps({"record": record, "output": output}))
'''
    res = guest_for(machine).python(script, job_id or "", str(lines), capture_output=True)
    data = json.loads(res.stdout)
    return data["record"], data["output"]


def wait_for_job(provider: Provider, name: str, machine: Instance, *,
                 job_id: str | None = None, poll: int = 10, max_wait: int = 0) -> int:
    job_id = _normalize_job_id(job_id)
    ensure_controller_ssh(provider, machine)
    guest = guest_for(machine)
    start = time.monotonic()
    while True:
        running = guest.active_jobs()
        still_running = (job_id in running) if job_id else bool(running)
        if not still_running:
            break
        if max_wait > 0 and (time.monotonic() - start) >= max_wait:
            raise RuntimeError(f"Wait limit ({max_wait}s) reached while job {running[0]} is still active")
        time.sleep(max(1, poll))
    record, output = read_job_logs(machine, job_id=job_id, lines=40)
    if record is None:
        print(f"{name}: no job records found")
        return 0
    # A record without a status belongs to a job whose supervisor was killed.
    code = record.get("exit_status")
    status_label = "timed out" if record.get("timed_out") else f"exit {code}"
    print(f"{name}: job {record.get('job', '?')} finished ({status_label})", flush=True)
    if output:
        print(output, flush=True)
    return code if isinstance(code, int) else 1


def cleanup_local_state(name: str, *, instance_id: str | None = None,
                        workspace_id: str | None = None, keep_log: bool = False) -> None:
    if instance_id:
        subprocess.run(["systemctl", "--user", "stop", bridge_unit(instance_id)], capture_output=True)
        known_hosts_path(instance_id).unlink(missing_ok=True)
    paths = [STATE / "manifests" / (name + ".json")]
    if not keep_log:
        paths.append(STATE / (name + "-build.log"))
    for path in paths:
        path.unlink(missing_ok=True)
    if workspace_id:
        save_bridge_records({}, remove=[workspace_id])


def delete_workspace(provider: Provider, name: str, *, force: bool = False, keep_log: bool = False) -> None:
    owner = api("users/me")["id"]
    workspace = None
    try:
        workspace = api("users/me/workspace/" + name)
    except urllib.error.HTTPError as error:
        if error.code != 404:
            raise
    if workspace is not None and workspace.get("template_name") and workspace["template_name"] != provider.template_name:
        raise RuntimeError(
            f"Workspace {name} belongs to template {workspace['template_name']}, not {provider.template_name}; "
            f"use the matching provider CLI"
        )
    matches = [item for item in provider.list_instances(owner) if item.name == name]
    if len(matches) > 1 and not force:
        ids = ", ".join(m.id for m in matches)
        raise RuntimeError(f"Multiple {provider.name.upper()} instances match {name} ({ids}); pass --force to proceed")
    machine = matches[0] if len(matches) == 1 else None
    if machine and machine.state == "running" and not force:
        try:
            ensure_controller_ssh(provider, machine)
            running = guest_for(machine).active_jobs()
            if running:
                raise RuntimeError(f"Job {running[0]} is still running; wait for it or pass --force")
        except subprocess.CalledProcessError as error:
            raise RuntimeError(
                f"Could not verify running jobs on {name} over SSH ({error}); retry or pass --force"
            ) from error
    if workspace is not None:
        run(["coder", "delete", name, "--yes"])
    elif matches:
        if not force:
            ids = ", ".join(m.id for m in matches)
            raise RuntimeError(
                f"Orphaned {provider.name.upper()} instance(s) for {name} ({ids}) have no Coder workspace; "
                f"pass --force to terminate them directly"
            )
        for orphan in matches:
            provider.terminate_instance(orphan)
            cleanup_local_state(name, instance_id=orphan.id, keep_log=keep_log)
        print(f"{name}: terminated orphaned {provider.name.upper()} instance(s)")
        return
    else:
        raise RuntimeError(f"Workspace {name} not found in Coder or {provider.name.upper()}")
    cleanup_local_state(name, instance_id=machine.id if machine else None,
                        workspace_id=workspace["id"] if workspace else None, keep_log=keep_log)
    print(f"{name}: deleted workspace, instance, and root disk")


def format_remaining(deadline: dt.datetime | None, now: dt.datetime) -> str:
    if deadline is None:
        return "-"
    delta = int((deadline - now).total_seconds())
    if delta <= 0:
        return "expired"
    minutes, secs = divmod(delta, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m" if hours else f"{minutes}m{secs:02d}s"


def list_workspaces(providers: list[Provider], *, as_json: bool = False) -> None:
    owner = api("users/me")["id"]
    coder_list = api("workspaces?q=owner%3Ame")["workspaces"]
    by_template = {p.template_name: p for p in providers}
    cloud_by_name: dict[tuple[str, str], Instance] = {}
    for prov in providers:
        try:
            for item in prov.list_instances(owner):
                cloud_by_name[(prov.name, item.name)] = item
        except Exception as error:
            print(f"warning: could not query {prov.name} instances: {error}", file=sys.stderr)
    now = dt.datetime.now(dt.timezone.utc)
    rows = []
    for ws in coder_list:
        prov = by_template.get(ws["template_name"])
        if not prov:
            continue
        inst = cloud_by_name.get((prov.name, ws["name"]))
        rows.append({
            "name": ws["name"],
            "provider": prov.name,
            "template": ws["template_name"],
            "coder_status": ws["latest_build"]["status"],
            "cloud_state": inst.state if inst else "missing",
            "size": inst.instance_type if inst else "-",
            "lease": format_remaining(inst.lease_expires_at, now) if inst and inst.state == "running" else "-",
            "keep": inst.keep_workspace if inst else False,
            "stopped_since": inst.tags.get("StoppedSince", "") if inst else "",
        })
    if as_json:
        print(json.dumps(rows, indent=2))
        return
    if not rows:
        print("No managed workspaces.")
        return
    header = f"{'NAME':24} {'PROV':4} {'STATE':9} {'SIZE':14} {'LEASE':9} {'KEEP':4}"
    print(header)
    for row in rows:
        print(f"{row['name']:24} {row['provider']:4} {row['cloud_state']:9} {row['size']:14} "
              f"{row['lease']:9} {'yes' if row['keep'] else 'no':4}")


def gc_workspaces(providers: list[Provider], settings: dict, *,
                  older_than_hours: int | None = None, dry_run: bool = False,
                  owner_id: str | None = None, workspaces: list[dict] | None = None) -> dict:
    """Enforce expired leases on running workers and delete stale stopped workspaces."""
    owner = owner_id or api("users/me")["id"]
    if older_than_hours is not None and older_than_hours < 0:
        raise ValueError("--older-than-hours must be >= 0")
    explicit_cutoff = older_than_hours is not None
    cutoff_hours = int(settings["delete_after_stopped_hours"]) if older_than_hours is None else older_than_hours
    ws_list = workspaces if workspaces is not None else api("workspaces?q=owner%3Ame")["workspaces"]
    coder_by_key = {(ws.get("template_name", ""), ws["name"]): ws for ws in ws_list}
    now = dt.datetime.now(dt.timezone.utc)
    stopped: list[str] = []
    deleted: list[str] = []
    marked: list[str] = []
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    for prov in providers:
        try:
            instances = prov.list_instances(owner)
        except Exception as error:
            print(f"warning: gc could not list {prov.name} instances: {error}", file=sys.stderr)
            continue
        for inst in instances:
            if not inst.name:
                continue
            lock_path = STATE / (re.sub(r"[^A-Za-z0-9_.-]", "_", inst.name) + ".lock")
            with lock_path.open("a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                try:
                    if not dry_run:
                        fresh = prov.get_instance(inst.id)
                        if isinstance(fresh, Instance):
                            inst = fresh
                    if inst.state == "running":
                        deadline = inst.lease_expires_at
                        if deadline is None or deadline <= now:
                            if not dry_run:
                                prov.stop_instance(inst)
                                subprocess.run(["systemctl", "--user", "stop", bridge_unit(inst.id)], capture_output=True)
                                if inst.stopped_since is not None:
                                    prov.set_tags(inst, {"StoppedSince": now.isoformat()})
                            stopped.append(f"{prov.name}:{inst.name}")
                        elif inst.stopped_since is not None and not dry_run:
                            prov.set_tags(inst, {"StoppedSince": ""})
                    elif inst.state == "stopped":
                        if inst.keep_workspace or (not explicit_cutoff and cutoff_hours <= 0):
                            continue
                        since = inst.stopped_since
                        if since is None:
                            if not dry_run:
                                prov.set_tags(inst, {"StoppedSince": now.isoformat()})
                            marked.append(f"{prov.name}:{inst.name}")
                            continue
                        age_hours = (now - since).total_seconds() / 3600.0
                        if age_hours >= cutoff_hours:
                            ws = coder_by_key.get((prov.template_name, inst.name))
                            tag_ws_id = inst.tags.get("WorkspaceId", "")
                            if ws and (not tag_ws_id or tag_ws_id == ws["id"]):
                                if not dry_run:
                                    run(["coder", "delete", inst.name, "--yes"])
                                    cleanup_local_state(inst.name, instance_id=inst.id, workspace_id=ws["id"])
                                    notify("Auto-deleted stale workspace",
                                           f"Deleted {prov.name} workspace {inst.name} (stopped {age_hours:.1f}h >= {cutoff_hours}h)")
                                deleted.append(f"{prov.name}:{inst.name}")
                            else:
                                print(f"warning: stale orphaned {prov.name} instance {inst.name} ({inst.id}) "
                                      f"has no matching Coder workspace; delete with coder-{prov.name} delete {inst.name} --force",
                                      file=sys.stderr)
                except Exception as error:
                    print(f"warning: gc failed for {prov.name}:{inst.name} ({inst.id}): {error}", file=sys.stderr)
    return {"stopped": stopped, "marked": marked, "deleted": deleted, "dry_run": dry_run}


def bridge_state(record: dict) -> str:
    if not record.get("instance"):
        return "inactive"
    res = subprocess.run(
        ["systemctl", "--user", "is-active", bridge_unit(record["instance"])],
        capture_output=True, text=True,
    )
    if res.returncode == 0:
        return "active"
    if isinstance(res.stdout, str) and res.stdout.strip() == "activating":
        return "activating"
    return "inactive"


def bridge_running(record: dict) -> bool:
    return bridge_state(record) == "active"


def configured_providers(settings: dict) -> list[Provider]:
    providers: list[Provider] = [AwsProvider(settings)]
    oci_provider = OciProvider(settings, state_dir=STATE)
    if oci_provider.infra_path.exists():
        providers.append(oci_provider)
    return providers


def reconcile(settings: dict, providers: list[Provider] | None = None) -> None:
    """Connect each successful dashboard start once, enforce OCI leases, and prune stale stopped workers."""
    registry_path = STATE / "dashboard-builds.json"
    registry = json.loads(registry_path.read_text()) if registry_path.exists() else {}
    active_providers = providers if providers is not None else configured_providers(settings)
    by_template = {p.template_name: p for p in active_providers}
    workspaces = api("workspaces?q=owner%3Ame")["workspaces"]
    owner = api("users/me")["id"]
    try:
        for workspace in workspaces:
            prov = by_template.get(workspace["template_name"])
            if not prov or workspace["name"].startswith("bake-"):
                continue
            previous = registry.get(workspace["id"], {})
            build = workspace["latest_build"]
            bridge_alive = bridge_running(previous)
            try:
                if should_connect(workspace, previous, bridge_alive, tuple(by_template.keys())):
                    with (STATE / (workspace["name"] + ".lock")).open("a") as lock:
                        try:
                            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            continue
                        latest = json.loads(registry_path.read_text()) if registry_path.exists() else {}
                        current = latest.get(workspace["id"], {})
                        is_new_build = current.get("build") != build["id"]
                        if not is_new_build and bridge_running(current):
                            continue
                        machine = prov.find_instance(workspace["name"], owner)
                        if machine.state != "running":
                            subprocess.run(["systemctl", "--user", "stop", bridge_unit(machine.id)], capture_output=True)
                            continue
                        try:
                            prov.assert_guard(instance_type=machine.tags.get("InstanceSize") or None)
                        except RuntimeError as guard_err:
                            print(f"warning: stopping guarded {prov.name} workspace {workspace['name']}: {guard_err}",
                                  file=sys.stderr)
                            prov.stop_instance(machine)
                            subprocess.run(["systemctl", "--user", "stop", bridge_unit(machine.id)], capture_output=True)
                            continue
                        if is_new_build:
                            connect(prov, workspace["name"], wait_timeout=15, restart_bridge=False)
                            save_bridge_records({workspace["id"]: {
                                "build": build["id"],
                                "instance": machine.id,
                                "provider": prov.name,
                                "public_ip": machine.public_ip,
                            }})
                        else:
                            reconnect_bridge(prov, machine)
                elif build["status"] in ("stopped", "deleted", "failed") and previous.get("instance"):
                    subprocess.run(["systemctl", "--user", "stop", bridge_unit(previous["instance"])],
                                   capture_output=True)
            except Exception as error:
                print(f"warning: reconcile failed for {workspace['name']}: {error}", file=sys.stderr)
    finally:
        # Always run periodic lease-stop + stale-workspace auto-delete regardless of bridge errors.
        stamp = STATE / "last-gc.ts"
        now_ts = time.time()
        last = float(stamp.read_text()) if stamp.exists() else 0.0
        if now_ts - last >= GC_INTERVAL_SECONDS:
            gc_workspaces(active_providers, settings, owner_id=owner, workspaces=workspaces)
            stamp.write_text(str(now_ts))


def build_parser(prog: str, default_provider: str, instance_types: tuple[str, ...], default_size: str,
                 guest_systems: tuple[str, ...]):
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Private Coder cloud workers with bounded leases and automatic stale cleanup. Default timeout: 300s.",
    )
    parser.add_argument("--provider", choices=("aws", "oci"), default=default_provider,
                        help="Cloud backend (default: " + default_provider + ")")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("setup")
    sub.add_parser("publish-template")
    sub.add_parser("reconcile")
    sub.add_parser("configure-auth")
    sub.add_parser("teardown-network")
    list_cmd = sub.add_parser("list")
    list_cmd.add_argument("--all", action="store_true", help="List workspaces across all configured providers")
    list_cmd.add_argument("--json", action="store_true", help="Machine-readable JSON output")
    gc_cmd = sub.add_parser("gc")
    gc_cmd.add_argument("--dry-run", action="store_true")
    gc_cmd.add_argument("--older-than-hours", type=int, default=None)
    gc_cmd.add_argument("--all", action="store_true")
    images_cmd = sub.add_parser("images")
    images_cmd.add_argument("--all", action="store_true", help="List private images across all configured providers")
    images_cmd.add_argument("--json", action="store_true")
    bake_cmd = sub.add_parser("bake-image")
    bake_cmd.add_argument("--spec", required=True, help="Path to image spec JSON (e.g. .coder-images/unity.json)")
    bake_cmd.add_argument("--instance-type", choices=list(instance_types), help="Temporary builder size")
    bake_cmd.add_argument("--timeout", type=int, default=2400, help="Max bake setup seconds (default 2400)")
    bake_cmd.add_argument("--force", action="store_true", help="Rebuild even if matching hash already exists")
    del_img_cmd = sub.add_parser("delete-image")
    del_img_cmd.add_argument("image", help="Scoped image name or cloud image ID")
    github_login = sub.add_parser("github-login-setup")
    github_login.add_argument("--port", type=int, default=8787)
    github_setup = sub.add_parser("github-setup")
    github_setup.add_argument("--port", type=int, default=8786)
    plan_command = sub.add_parser("plan")
    plan_command.add_argument("--manifest", required=True)
    workspace_actions = (
        "authorize", "authorize-unity", "create", "sync", "link", "links", "resume", "connect",
        "stop", "delete", "keep", "upgrade", "status", "hold", "extend",
        "run", "wait", "logs", "fetch",
    )
    for action in workspace_actions:
        command = sub.add_parser(action)
        command.add_argument("workspace")
        if action == "authorize":
            command.add_argument("--repo", required=True)
            command.add_argument("--write", action="store_true", help="Grant repository contents write until token expiry")
        if action == "authorize-unity":
            mode_group = command.add_mutually_exclusive_group()
            mode_group.add_argument("--login", action="store_true", help="Sign into Unity CLI on the worker and cache auth locally")
            mode_group.add_argument("--return", dest="return_license", action="store_true", help="Return returnable Unity licenses and clear worker Unity session")
            mode_group.add_argument("--license", help="Enterprise/Industry offline Unity_lic.ulf path")
            mode_group.add_argument("--create-alf", action="store_true", help="Generate an offline .alf request (Enterprise/Industry)")
            command.add_argument("--alf-out", help="Output path when --create-alf is set")
        if action in ("hold", "extend", "run"):
            command.add_argument("--timeout", type=int, default=300, help="Finite timeout in seconds; default 300")
        if action == "create":
            command.add_argument("--manifest")
            command.add_argument("--os", choices=guest_systems,
                                 help="Worker operating system (default: the image's, or linux)")
            command.add_argument("--instance-type", choices=list(instance_types),
                                 help=f"Machine size (default: {default_size}, or a larger one the system needs)")
            command.add_argument("--disk-gb", type=int, default=None, help="Root disk size in GiB (AWS: 30-100, OCI: 50-100)")
            command.add_argument("--image", help="Private baked image name or cloud ID (see images)")
            command.add_argument("--keep", action="store_true", help="Exempt from automatic stopped-workspace deletion")
        if action in ("create", "link"):
            command.add_argument("--thread-id", default=os.environ.get("T3_THREAD_ID"), required=action == "link")
            command.add_argument("--thread-url", help="Explicit HTTP(S) T3 thread link")
        if action == "run":
            command.add_argument("--project", help="Project name matching projects[].name in the manifest")
            command.add_argument("--wait", action="store_true", help="Wait for the job to finish and print its result")
            command.add_argument("--poll", type=int, default=10, help="Poll interval in seconds when --wait is set")
            command.description = "Run one detached job. Put job arguments after --. Default timeout: 300s."
        if action == "wait":
            command.add_argument("--job", help="Specific coder-job-<id> unit name")
            command.add_argument("--poll", type=int, default=10, help="Poll interval in seconds")
            command.add_argument("--timeout", type=int, default=0, help="Max seconds to wait (0 = until job ends)")
        if action == "logs":
            command.add_argument("--job", help="Specific coder-job-<id> unit name")
            command.add_argument("--lines", type=int, default=80, help="Tail line count (0 = full log)")
        if action == "delete":
            command.add_argument("--force", action="store_true", help="Delete even if a job is currently running")
        if action == "keep":
            command.add_argument("--off", action="store_true", help="Re-enable automatic deletion after stopping")
        if action == "sync":
            command.add_argument("--manifest", required=True)
    return parser


def main(default_provider: str = "aws", prog: str | None = None) -> int:
    os.umask(0o077)
    settings = load_settings()
    cli = sys.argv[1:]
    # Peek at --provider early so --instance-type choices match the selected backend.
    selected_provider = default_provider
    for idx, token in enumerate(cli):
        if token == "--":
            break
        if token == "--provider" and idx + 1 < len(cli):
            selected_provider = cli[idx + 1]
        elif token.startswith("--provider="):
            selected_provider = token.split("=", 1)[1]
    proto = AwsProvider if selected_provider == "aws" else OciProvider
    parser = build_parser(prog or f"coder-{selected_provider}", selected_provider,
                          proto.instance_types, proto.default_instance_type, proto.guest_systems)
    separator = cli.index("--") if "--" in cli else len(cli)
    job_command = cli[separator + 1:]
    args = parser.parse_args(cli[:separator])

    if args.action in ("github-setup", "github-login-setup"):
        STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
        setup_lock = (STATE / "github-setup.lock").open("a")
        try:
            fcntl.flock(setup_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("GitHub setup is already running; use its existing setup URL")
        library("github").setup(
            STATE / ("github-login" if args.action == "github-login-setup" else "github"),
            args.port, owner=settings["github_owner"], app_name=settings["github_app_name"],
            login_url=settings["coder_url"] if args.action == "github-login-setup" else None,
        )
        return 0
    if args.action == "plan":
        print(json.dumps(transfer_library().inventory(args.manifest), indent=2))
        return 0
    if args.action in ("create", "sync") and args.manifest:
        print(json.dumps(transfer_library().inventory(args.manifest), indent=2), flush=True)
    if args.action == "run" and not job_command:
        parser.error("run requires a command after --")
    if hasattr(args, "workspace") and not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,30}[a-zA-Z0-9])?", args.workspace):
        parser.error("workspace names must be 1–32 letters, digits or internal hyphens")
    if args.action == "gc" and args.older_than_hours is not None and args.older_than_hours < 0:
        parser.error("--older-than-hours must be >= 0")
    if args.action == "bake-image" and args.timeout <= 0:
        parser.error("--timeout must be positive")
    origin = thread_origin(settings, args.thread_id, args.thread_url) if args.action in ("create", "link") else None
    if args.action == "create" and os.environ.get("CODEX_INTERNAL_ORIGINATOR_OVERRIDE") == "T3 Code" and not args.thread_id:
        parser.error("T3 agents must supply --thread-id from t3_thread_configure; CODEX_THREAD_ID is a different ID")

    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    STATE.chmod(0o700)
    if args.action == "reconcile":
        reconcile(settings)
        return 0

    provider = make_provider(args.provider, settings, bootstrap=args.action in ("setup", "configure-auth"))
    if isinstance(provider, OciProvider) and not provider.enabled and args.action not in OCI_CLEANUP_ACTIONS:
        raise RuntimeError(oci_provider.DISABLED_MESSAGE)
    # Cloud-only or self-locking commands do not require local Coder or the global setup.lock.
    if args.action == "images":
        providers = configured_providers(settings) if args.all else [provider]
        list_images_cmd(providers, as_json=args.json)
        return 0
    if args.action == "delete-image":
        deleted = provider.delete_image(args.image)
        print(f"Deleted private {provider.name.upper()} image {deleted['name']} ({deleted['id']})")
        return 0
    if args.action == "configure-auth":
        if not isinstance(provider, AwsProvider):
            raise RuntimeError("configure-auth applies to AWS only; OCI uses ~/.oci/config")
        provider.configure_auth()
        return 0
    if args.action == "teardown-network":
        if not isinstance(provider, OciProvider):
            raise RuntimeError("teardown-network applies to OCI only")
        provider.teardown_network()
        return 0
    if args.action == "list":
        providers = configured_providers(settings) if args.all else [provider]
        list_workspaces(providers, as_json=args.json)
        return 0
    if args.action == "gc":
        providers = configured_providers(settings) if args.all else [provider]
        result = gc_workspaces(providers, settings, older_than_hours=args.older_than_hours, dry_run=args.dry_run)
        print(json.dumps(result, indent=2))
        return 0
    if args.action == "bake-image":
        bake_image(provider, settings, spec_path=args.spec, instance_type=args.instance_type,
                   timeout=args.timeout, force=args.force)
        return 0
    if args.action == "links":
        show_links(args.workspace, settings, provider.filter_hint)
        return 0
    if args.action in ("wait", "logs"):
        owner = api("users/me")["id"]
        machine = provider.find_instance(args.workspace, owner)
        if machine.state != "running":
            msg = ("Workspace is not running; resume it to inspect logs"
                   if args.action == "wait" else "Resume the workspace before reading logs")
            raise RuntimeError(msg)
        if args.action == "wait":
            return wait_for_job(provider, args.workspace, machine, job_id=args.job, poll=args.poll, max_wait=args.timeout)
        ensure_controller_ssh(provider, machine)
        record, output = read_job_logs(machine, job_id=args.job, lines=args.lines)
        if record is None:
            print(f"{args.workspace}: no job records found")
            return 0
        print(json.dumps(record, indent=2))
        if output:
            print("--- output ---")
            print(output)
        return 0

    lock = (STATE / (getattr(args, "workspace", "setup") + ".lock")).open("a")
    fcntl.flock(lock, fcntl.LOCK_EX)
    try:
        return _run_locked_action(args, provider, settings, origin, job_command, parser, lock)
    finally:
        lock.close()


def _run_locked_action(args, provider: Provider, settings: dict, origin: dict | None,
                       job_command: list[str], parser: argparse.ArgumentParser, lock) -> int:
    if args.action in ("setup", "publish-template"):
        publish(provider, settings, refresh_guard=args.action == "setup")
        return 0
    owner = api("users/me")["id"]
    if args.action == "authorize":
        authorize_repository(provider, args.workspace, args.repo, write=args.write)
        return 0
    if args.action == "authorize-unity":
        authorize_unity(provider, args.workspace, license_path=args.license,
                        create_alf=args.create_alf, alf_out=args.alf_out,
                        login=args.login, return_license=args.return_license)
        return 0
    if args.action == "upgrade":
        upgrade(provider, args.workspace)
        return 0
    if args.action == "delete":
        delete_workspace(provider, args.workspace, force=args.force)
        return 0

    if args.action in ("create", "resume"):
        if args.action == "create":
            image_info = provider.resolve_image_info(args.image) if args.image else {}
            image_os = image_info.get("os", "linux") if image_info else None
            if args.os and image_os and args.os != image_os:
                raise RuntimeError(f"Image {args.image} is {image_os}, not {args.os}")
            guest_type = GUESTS[args.os or image_os or "linux"]
            size = args.instance_type or guest_type.default_instance_type or provider.default_instance_type
            check_guest_size(guest_type, size)
            size_arch = provider.image_arch_for_size(size)
            if image_info.get("arch") and image_info["arch"] != size_arch:
                raise RuntimeError(f"Image {args.image} is {image_info['arch']}, incompatible with "
                                   f"--instance-type {size} ({size_arch})")
            min_gb = max(minimum_disk_gb(provider, guest_type), int(image_info.get("disk_gb") or 0))
            disk_gb = min_gb if args.disk_gb is None else args.disk_gb
            if not (min_gb <= disk_gb <= 100):
                parser.error(f"--disk-gb must be between {min_gb} and 100 for this {guest_type.name} "
                             f"{provider.name} {'image' if args.image else 'worker'}")
            provider.assert_guard(instance_type=size, check_create=True, disk_gb=disk_gb)
            create_workspace(provider, args.workspace, guest_os=guest_type.name, instance_type=size,
                             disk_gb=disk_gb, image_id=image_info.get("id", ""), keep=args.keep, origin=origin)
            show_links(args.workspace, settings, provider.filter_hint)
            connect(provider, args.workspace)
            if args.manifest:
                sync_projects(provider, args.workspace, provider.find_instance(args.workspace, owner), args.manifest)
            return 0
        machine = provider.find_instance(args.workspace, owner)
        provider.assert_guard(instance_type=machine.tags.get("InstanceSize") or None, check_create=True, check_quota=False)
        if machine.state == "running":
            workspace = api("users/me/workspace/" + args.workspace)
            if workspace["latest_build"]["status"] == "failed":
                ensure_controller_ssh(provider, machine)
                if guest_for(machine).active_jobs():
                    raise RuntimeError("Preserve the active job; reconcile Coder after it finishes")
                transition(args.workspace, "start")
            connect(provider, args.workspace)
            return 0
        renew(provider, machine, guest_for(machine).boot_allowance)
        workspace = api("users/me/workspace/" + args.workspace)
        if workspace["latest_build"]["status"] != "stopped":
            transition(args.workspace, "stop")
        transition(args.workspace, "start")
        connect(provider, args.workspace)
        return 0

    machine = provider.find_instance(args.workspace, owner)
    if args.action == "sync":
        if machine.state != "running":
            raise RuntimeError("Resume the workspace before syncing sources")
        sync_projects(provider, args.workspace, machine, args.manifest)
    elif args.action == "link":
        if machine.tags.get("T3ThreadId") and machine.tags["T3ThreadId"] != args.thread_id:
            raise RuntimeError("Workspace already has a different creating thread; refusing to replace its origin")
        if machine.state != "stopped":
            raise RuntimeError("Link an existing workspace while it is stopped, to preserve active jobs")
        transition(args.workspace, "stop", origin)
        show_links(args.workspace, settings, provider.filter_hint)
    elif args.action == "keep":
        value = "false" if args.off else "true"
        provider.set_tags(machine, {"KeepWorkspace": value})
        print(f"{args.workspace}: KeepWorkspace={value}")
    elif args.action == "status":
        print(json.dumps({
            "provider": provider.name,
            "instance": machine.id,
            "state": machine.state,
            "type": machine.instance_type,
            "public_ip": machine.public_ip,
            "keep": machine.keep_workspace,
            "tags": [{"Key": k, "Value": v} for k, v in sorted(machine.tags.items())],
        }, indent=2))
    elif args.action == "stop":
        transition(args.workspace, "stop")
        subprocess.run(["systemctl", "--user", "stop", bridge_unit(machine.id)], capture_output=True)
        try:
            provider.set_tags(machine, {"StoppedSince": dt.datetime.now(dt.timezone.utc).isoformat()})
        except Exception:
            pass
    elif args.action == "connect":
        connect(provider, args.workspace)
    elif args.action in ("hold", "extend", "run"):
        if args.timeout <= 0:
            parser.error("timeout must be positive and finite")
        if machine.state != "running":
            raise RuntimeError("Resume the workspace before running commands or holding leases")
        ensure_controller_ssh(provider, machine)
        guest = guest_for(machine)
        if args.action == "hold":
            acquire_lease(provider, machine, args.timeout + 300, owner="hold")
        elif args.action == "extend":
            jobs = guest.active_jobs(include_finishing=False)
            if len(jobs) != 1:
                raise RuntimeError("extend requires exactly one running job (use hold for idle/interactive work)")
            job = jobs[0]
            lease_owner = f"job:{job}"
            acquire_lease(provider, machine, args.timeout + 300, owner=lease_owner)
            try:
                guest.extend_job(job, args.timeout)
            except BaseException:
                try:
                    if job not in guest.active_jobs(include_finishing=False):
                        release_lease(provider, machine, owner=lease_owner)
                except Exception:
                    pass
                raise
            if job not in guest.active_jobs(include_finishing=False):
                release_lease(provider, machine, owner=lease_owner)
                raise RuntimeError(f"Job {job} finished before extend completed")
        else:
            if guest.active_jobs():
                raise RuntimeError("A job is already running; this worker runs one job at a time")
            directory = (project_record(args.workspace, machine)["projects"].get(args.project)
                         if args.project else guest.projects_dir)
            if not directory:
                raise RuntimeError(f"Unknown manifest project: {args.project}")
            job = "coder-job-" + uuid.uuid4().hex[:12]
            lease_owner = f"job:{job}"
            acquire_lease(provider, machine, args.timeout + 300, owner=lease_owner)
            try:
                guest.start_job(job, directory=directory, timeout=args.timeout, command=job_command)
            except BaseException:
                # Only release the job lease if the job is confirmed not to have started.
                try:
                    if job not in guest.active_jobs():
                        release_lease(provider, machine, owner=lease_owner)
                except Exception:
                    pass
                raise
            print(f"Detached job {job}; timeout {args.timeout}s; use coder-{provider.name} wait/fetch {args.workspace}", flush=True)
            if args.wait:
                lock.close()
                return wait_for_job(provider, args.workspace, machine, job_id=job, poll=args.poll)
    elif args.action == "fetch":
        if machine.state != "running":
            raise RuntimeError("Resume the stopped workspace before fetching its preserved results")
        ensure_controller_ssh(provider, machine)
        guest = guest_for(machine)
        if guest.active_jobs():
            raise RuntimeError(f"Wait for the registered job before collecting (use coder-{provider.name} wait {args.workspace})")
        target = STATE / "results" / args.workspace
        target.mkdir(parents=True, exist_ok=True)
        with scoped_lease(provider, machine, 300, f"op:fetch-{uuid.uuid4().hex[:8]}"):
            if guest.has_directory(guest.jobs_dir):
                guest.download(guest.jobs_dir, target)
            if (STATE / "manifests" / (args.workspace + ".json")).exists() or "SourceSnapshot" in machine.tags:
                fetch_projects(provider, args.workspace, machine)
        print(f"Results retrieved into {target}")
    return 0


def run_cli(default_provider: str = "aws", prog: str | None = None) -> None:
    label = prog or f"coder-{default_provider}"
    try:
        code = main(default_provider=default_provider, prog=label)
        if code:
            sys.exit(code)
    except subprocess.CalledProcessError as error:
        print(f"{label}: command failed ({error.returncode}): {shlex.join(error.cmd)}", file=sys.stderr)
        if error.stderr:
            err = error.stderr.decode("utf-8", "replace") if isinstance(error.stderr, bytes) else error.stderr
            print(err.strip(), file=sys.stderr)
        sys.exit(1)
    except Exception as error:
        if isinstance(error, (RuntimeError, ValueError, urllib.error.URLError, FileNotFoundError)) or type(error).__name__ in ("ClientError", "ServiceError"):
            print(f"{label}: {error}", file=sys.stderr)
            sys.exit(1)
        raise
