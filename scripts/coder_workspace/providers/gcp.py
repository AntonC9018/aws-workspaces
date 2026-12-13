"""Google Cloud Compute Engine provider backend driven through the gcloud CLI."""
from __future__ import annotations

import base64
import datetime as dt
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Callable

from .base import Instance, Provider
from .gcp_meter import SpendLedger, hourly_rate, projected_cost

MACHINE_TYPES = {
    "e2-small": "2 vCPU (shared) / 2 GiB",
    "e2-medium": "2 vCPU (shared) / 4 GiB",
    "e2-standard-2": "2 vCPU / 8 GiB",
    "e2-standard-4": "4 vCPU / 16 GiB",
    "e2-standard-8": "8 vCPU / 32 GiB",
}
MIN_DISK_GB = 30
MAX_DISK_GB = 100
NETWORK_NAME = "coder-workspaces"
SUBNET_RANGE = "10.42.0.0/24"
STATE_DIR = Path.home() / ".local/state/coder-workspaces"
REQUIRED_SERVICES = ("compute.googleapis.com", "cloudbilling.googleapis.com", "billingbudgets.googleapis.com")
IMAGE_REF_RE = re.compile(r"^projects/[a-z][a-z0-9-]{4,28}[a-z0-9]/global/images/[a-z](?:[-a-z0-9]{0,61}[a-z0-9])?$")
# Metadata keys owned by the guest/bootstrap rather than the controller's tag view.
SYSTEM_METADATA = {"ssh-keys", "enable-oslogin", "block-project-ssh-keys", "user-data", "user-data-encoding"}
# Controller tags that GCE also stores as labels, so gcloud filters can select them.
LABEL_TAGS = {
    "ManagedBy": "managed_by",
    "WorkspaceId": "workspace_id",
    "OwnerId": "owner_id",
    "InstanceSize": "instance_size",
    "KeepWorkspace": "keep_workspace",
}
STATES = {
    "PROVISIONING": "starting",
    "STAGING": "starting",
    "RUNNING": "running",
    "STOPPING": "stopping",
    "SUSPENDING": "stopping",
    "TERMINATED": "stopped",
    "SUSPENDED": "stopped",
}


def gcloud(args: list[str]):
    """Run one gcloud command non-interactively and parse its JSON output."""
    output = subprocess.run(["gcloud", *args, "--format=json", "--quiet"],
                            check=True, text=True, capture_output=True).stdout
    return json.loads(output) if output.strip() else None


def label_value(value: str) -> str:
    """Coerce a value into GCE's label charset: lowercase letters, digits, '-' and '_', at most 63 chars."""
    return re.sub(r"[^a-z0-9_-]", "-", value.lower())[:63]


def dict_argument(values: dict[str, str]) -> str:
    """Encode KEY=VALUE pairs for gcloud with a delimiter that occurs in no key or value."""
    text = "".join(f"{key}{value}" for key, value in values.items())
    delimiter = next(d for d in "|;~#!@" if d not in text)
    return f"^{delimiter}^" + delimiter.join(f"{key}={value}" for key, value in values.items())


def _basename(url: str) -> str:
    return url.rstrip("/").rsplit("/", 1)[-1]


class GcpProvider(Provider):
    name = "gcp"
    template_name = "gcp-private"
    display_name = "GCP private workspace"
    template_description = "Private SSH bridge on Compute Engine; five-minute leases, max-run-duration backstop, project budget alerts."
    default_instance_type = "e2-small"
    instance_types = tuple(MACHINE_TYPES)
    template_env_var = "CODER_GCP_TEMPLATE"
    min_disk_gb = MIN_DISK_GB

    def __init__(self, settings: dict, *, state_dir: Path | None = None,
                 runner: Callable[[list[str]], object] | None = None):
        self.settings = settings
        self.project = settings["gcp_project"]
        self.region = settings["gcp_region"]
        self.zone = settings["gcp_zone"]
        self.manager = settings["managed_by"]
        self.state_dir = state_dir or STATE_DIR
        self._runner = runner or gcloud
        self.spend_cap = float(settings["gcp_spend_cap_usd"])
        self.stopped_retention_hours = int(settings["delete_after_stopped_hours"])
        self._clock = lambda: dt.datetime.now(dt.timezone.utc)

    def unavailable_reason(self) -> str | None:
        return None if self.project else "GCP workers are not configured (set gcp_project, then run coder-gcp setup)"

    @property
    def filter_hint(self) -> str:
        return (f"GCP project {self.project or '(unset)'}: labels.managed_by={label_value(self.manager)}; "
                f"Coder filter: template:{self.template_name}")

    @property
    def infra_path(self) -> Path:
        return self.state_dir / "gcp-infra.json"

    def gcloud(self, *args: str):
        return self._runner([*args, "--project", self.project])

    def load_infra(self) -> dict:
        if not self.infra_path.exists():
            raise RuntimeError("GCP infrastructure is not initialized; run coder-gcp setup first")
        return json.loads(self.infra_path.read_text())

    # Setup and teardown

    def _billing_account(self) -> str:
        info = self.gcloud("billing", "projects", "describe", self.project) or {}
        if not info.get("billingEnabled"):
            raise RuntimeError(f"Project {self.project} has no billing account; link the account holding your credits first")
        return _basename(info["billingAccountName"])

    def _ensure_network(self) -> str:
        description = f"ManagedBy={self.manager}"
        networks = self.gcloud("compute", "networks", "list", f"--filter=name={NETWORK_NAME}") or []
        if not networks:
            self.gcloud("compute", "networks", "create", NETWORK_NAME, "--subnet-mode=custom",
                        f"--description={description}")
        elif networks[0].get("description") != description:
            raise RuntimeError(f"Network {NETWORK_NAME} exists but is not managed by {self.manager}")
        subnets = self.gcloud("compute", "networks", "subnets", "list", f"--filter=name={NETWORK_NAME}",
                              f"--regions={self.region}") or []
        if not subnets:
            self.gcloud("compute", "networks", "subnets", "create", NETWORK_NAME, f"--network={NETWORK_NAME}",
                        f"--region={self.region}", f"--range={SUBNET_RANGE}", f"--description={description}")
        return f"projects/{self.project}/regions/{self.region}/subnetworks/{NETWORK_NAME}"

    def _ensure_budget(self, billing_account: str) -> str:
        display = f"{self.manager}-{self.project}"[:60]
        # Budget calls are billed to this project's quota, which user credentials otherwise lack.
        quota = f"--billing-project={self.project}"
        budgets = self._runner(["billing", "budgets", "list", f"--billing-account={billing_account}", quota]) or []
        for budget in budgets:
            if budget.get("displayName") == display:
                return budget["name"]
        # Gross cost (before credits) shows how much of the monthly credit grant has been used.
        created = self._runner([
            "billing", "budgets", "create", f"--billing-account={billing_account}",
            f"--display-name={display}", f"--budget-amount={self.settings['gcp_budget_usd']}",
            f"--filter-projects=projects/{self.project}", "--credit-types-treatment=exclude-all-credits",
            "--threshold-rule=percent=0.5", "--threshold-rule=percent=0.9", "--threshold-rule=percent=1.0", quota,
        ]) or {}
        print(f"GCP budget {display} created ({self.settings['gcp_budget_usd']} in the billing account's currency, "
              f"alerts at 50/90/100% of gross cost)")
        return created.get("name", display)

    def setup(self, *, bootstrap: bool = False) -> None:
        reason = self.unavailable_reason()
        if reason:
            raise RuntimeError(reason)
        billing_account = self._billing_account()
        self.gcloud("services", "enable", *REQUIRED_SERVICES)
        subnetwork = self._ensure_network()
        try:
            budget = self._ensure_budget(billing_account)
        except subprocess.CalledProcessError as error:
            raise RuntimeError(
                "Could not create the GCP budget alert; grant yourself Billing Account Costs Manager "
                f"on {billing_account} and rerun setup ({(error.stderr or '').strip()})") from error
        infra = {
            "project": self.project, "region": self.region, "zone": self.zone,
            "network": NETWORK_NAME, "subnetwork": subnetwork,
            "billing_account": billing_account, "budget": budget,
        }
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        temp = self.infra_path.with_suffix(".tmp")
        temp.write_text(json.dumps(infra, indent=2))
        temp.chmod(0o600)
        os.replace(temp, self.infra_path)
        print(f"GCP network {NETWORK_NAME} and budget ready in {self.project} ({self.zone})")

    def teardown_network(self) -> None:
        if self.list_instances():
            raise RuntimeError("Delete all GCP coder workspaces before tearing down the shared network")
        networks = self.gcloud("compute", "networks", "list", f"--filter=name={NETWORK_NAME}") or []
        if networks and networks[0].get("description") != f"ManagedBy={self.manager}":
            raise RuntimeError(f"Refusing to delete network {NETWORK_NAME}: not managed by {self.manager}")
        if networks:
            self.gcloud("compute", "networks", "subnets", "delete", NETWORK_NAME, f"--region={self.region}")
            self.gcloud("compute", "networks", "delete", NETWORK_NAME)
        self.infra_path.unlink(missing_ok=True)
        print("GCP workspace network removed; the budget alert remains on the billing account")

    # Guard and template

    def assert_guard(self, *, instance_type: str | None = None, check_create: bool = False,
                     check_quota: bool = True, disk_gb: int | None = None,
                     lease_seconds: int | None = None) -> None:
        reason = self.unavailable_reason()
        if reason:
            raise RuntimeError(reason)
        infra = self.load_infra()
        if instance_type and instance_type not in MACHINE_TYPES:
            raise RuntimeError(f"Unsupported GCP machine type: {instance_type}")
        if check_create and not instance_type:
            raise RuntimeError("GCP machine type is missing; cannot verify safeguards")
        if disk_gb is not None and not MIN_DISK_GB <= disk_gb <= MAX_DISK_GB:
            raise RuntimeError(f"GCP disk must be {MIN_DISK_GB}-{MAX_DISK_GB} GiB")
        if check_create and not infra.get("budget"):
            raise RuntimeError("GCP budget alert is missing; rerun coder-gcp setup")
        self._assert_spend(instance_type, check_create=check_create, disk_gb=disk_gb, lease_seconds=lease_seconds)

    # Spend meter

    @property
    def ledger_path(self) -> Path:
        return self.state_dir / "gcp-spend.json"

    def refresh_spend(self, *, force: bool = False) -> SpendLedger:
        """Fold the current instances and images into the ledger (at most once a minute unless forced)."""
        ledger = SpendLedger(self.ledger_path)
        now = self._clock()
        if force or not ledger.is_fresh(now):
            query = f"--filter=labels.managed_by={label_value(self.manager)}"
            instances = self.gcloud("compute", "instances", "list", f"--zones={self.zone}", query) or []
            images = self.gcloud("compute", "images", "list", "--no-standard-images", query) or []
            ledger.observe(instances, images, now)
            ledger.save()
        return ledger

    def _assert_spend(self, instance_type: str | None, *, check_create: bool, disk_gb: int | None,
                      lease_seconds: int | None) -> None:
        planning = check_create or lease_seconds is not None
        spent = self.refresh_spend(force=planning).month_to_date(self._clock())
        hint = "raise gcp_spend_cap_usd only if the credit still covers it"
        if spent >= self.spend_cap:
            raise RuntimeError(f"GCP spend cap reached: month-to-date estimate ${spent:.2f} >= "
                               f"gcp_spend_cap_usd ${self.spend_cap:.2f} ({hint})")
        if not planning:
            return
        run_hours = max(1.0, (lease_seconds or 0) / 3600)
        # A new disk is billed while running and while stopped until automatic deletion.
        disk_hours = run_hours + self.stopped_retention_hours if disk_gb else 0
        projected = projected_cost(instance_type or "", run_hours=run_hours, disk_gb=disk_gb or 0, disk_hours=disk_hours)
        if spent + projected > self.spend_cap:
            raise RuntimeError(f"GCP spend cap: month-to-date estimate ${spent:.2f} + projected ${projected:.2f} "
                               f"exceeds gcp_spend_cap_usd ${self.spend_cap:.2f} ({hint})")

    def enforce_spend_cap(self) -> None:
        if self.unavailable_reason() or not self.infra_path.exists():
            return
        spent = self.refresh_spend().month_to_date(self._clock())
        if spent < self.spend_cap:
            return
        for machine in self.list_instances():
            if machine.state in ("starting", "running"):
                print(f"warning: stopping GCP workspace {machine.name or machine.id}: month-to-date estimate "
                      f"${spent:.2f} reached gcp_spend_cap_usd ${self.spend_cap:.2f}", file=sys.stderr)
                self.stop_instance(machine)

    def usage_report(self) -> str:
        now = self._clock()
        ledger = self.refresh_spend(force=True)
        rows = sorted(ledger.breakdown(now).items(), key=lambda item: -item[1])
        lines = [f"{name:40} ${cost:7.2f}" for name, cost in rows]
        lines.append(f"{'Month-to-date estimate (list prices)':40} ${sum(c for _, c in rows):7.2f}")
        lines.append(f"{'gcp_spend_cap_usd':40} ${self.spend_cap:7.2f}")
        lines.append(f"Running cost per hour: e2-small ${hourly_rate('e2-small'):.4f} ... "
                     f"e2-standard-8 ${hourly_rate('e2-standard-8'):.4f} (incl. external IPv4)")
        return "\n".join(lines)

    def publish_variables(self, *, ssh_public_key: str, ssh_cidr: str,
                          agent_name: str, agent_email: str) -> dict[str, str]:
        infra = self.load_infra()
        return {
            "project": self.project,
            "region": self.region,
            "zone": self.zone,
            "network": infra["network"],
            "subnetwork": infra["subnetwork"],
            "base_image": self.settings["gcp_image"],
            "max_run_hours": self.settings["gcp_max_run_hours"],
            "managed_by": self.manager,
            "managed_by_label": label_value(self.manager),
            "coder_url": self.settings["coder_url"],
            "ssh_public_key": ssh_public_key,
            "ssh_cidr": ssh_cidr,
            "agent_name": agent_name,
            "agent_email": agent_email,
        }

    # Instances

    def _to_instance(self, raw: dict) -> Instance:
        metadata = {item["key"]: item.get("value", "") for item in raw.get("metadata", {}).get("items", [])}
        labels = raw.get("labels", {})
        tags = {key: value for key, value in metadata.items() if key not in SYSTEM_METADATA}
        for tag, label in LABEL_TAGS.items():
            if label in labels:
                tags.setdefault(tag, labels[label])
        if "keep_workspace" in labels:
            tags["KeepWorkspace"] = labels["keep_workspace"]
        interfaces = raw.get("networkInterfaces") or [{}]
        access = interfaces[0].get("accessConfigs") or [{}]
        disks = raw.get("disks") or [{}]
        return Instance(
            id=raw["name"],
            name=tags.get("WorkspaceName", ""),
            state=STATES.get(raw.get("status", ""), raw.get("status", "").lower()),
            public_ip=access[0].get("natIP", ""),
            instance_type=labels.get("instance_size") or _basename(raw.get("machineType", "")),
            provider=self.name,
            tags=tags,
            raw={"metadata": metadata, "boot_disk": _basename(disks[0].get("source", "")),
                 "zone": _basename(raw.get("zone", self.zone))},
        )

    def list_instances(self, owner_id: str | None = None) -> list[Instance]:
        if not self.project:
            return []
        query = f"labels.managed_by={label_value(self.manager)}"
        if owner_id:
            query += f" AND labels.owner_id={label_value(owner_id)}"
        found = self.gcloud("compute", "instances", "list", f"--zones={self.zone}", f"--filter={query}") or []
        return [self._to_instance(item) for item in found]

    def get_instance(self, instance_id: str) -> Instance:
        return self._to_instance(self.gcloud("compute", "instances", "describe", instance_id, f"--zone={self.zone}"))

    def set_tags(self, machine: Instance, tags: dict[str, str]) -> None:
        if "KeepWorkspace" in tags:
            self.gcloud("compute", "instances", "update", machine.id, f"--zone={self.zone}",
                        f"--update-labels=keep_workspace={label_value(tags['KeepWorkspace'])}")
        additions = {key: value for key, value in tags.items() if value}
        removals = [key for key, value in tags.items() if not value]
        if additions:
            self.gcloud("compute", "instances", "add-metadata", machine.id, f"--zone={self.zone}",
                        "--metadata=" + dict_argument(additions))
        if removals:
            self.gcloud("compute", "instances", "remove-metadata", machine.id, f"--zone={self.zone}",
                        "--keys=" + ",".join(removals))
        machine.tags.update(additions)
        for key in removals:
            machine.tags.pop(key, None)

    def _firewall_name(self, machine: Instance) -> str:
        return f"coder-{machine.tags.get('WorkspaceId', '')}-ssh"

    def ensure_ssh_access(self, machine: Instance, ssh_cidr: str) -> bool:
        """Point the workspace's TCP/22 firewall rule at the controller's current IPv4 address."""
        if not machine.tags.get("WorkspaceId"):
            return False
        name = self._firewall_name(machine)
        rules = self.gcloud("compute", "firewall-rules", "list", f"--filter=name={name}") or []
        if not rules or rules[0].get("sourceRanges") == [ssh_cidr]:
            return False
        self.gcloud("compute", "firewall-rules", "update", name, f"--source-ranges={ssh_cidr}")
        return True

    def stop_instance(self, machine: Instance) -> None:
        self.gcloud("compute", "instances", "stop", machine.id, f"--zone={self.zone}", "--async")

    def terminate_instance(self, machine: Instance) -> None:
        self.gcloud("compute", "instances", "delete", machine.id, f"--zone={self.zone}", "--delete-disks=all")
        if machine.tags.get("WorkspaceId"):
            name = self._firewall_name(machine)
            if self.gcloud("compute", "firewall-rules", "list", f"--filter=name={name}"):
                self.gcloud("compute", "firewall-rules", "delete", name)

    def read_userdata(self, machine: Instance) -> bytes:
        metadata = machine.raw.get("metadata") or {}
        if "user-data" not in metadata:
            metadata = self.get_instance(machine.id).raw["metadata"]
        value = metadata["user-data"]
        if metadata.get("user-data-encoding") == "base64":
            return base64.b64decode(value)
        return value.encode()

    # Images

    def default_builder_type(self, arch: str) -> str:
        if arch != "amd64":
            raise RuntimeError("GCP template supports amd64 images only")
        return "e2-standard-4"

    def base_image_id(self, arch: str) -> str:
        return self.settings["gcp_image"]

    def _image_ref(self, name: str) -> str:
        return f"projects/{self.project}/global/images/{name}"

    def list_images(self, *, include_pending: bool = False) -> list[dict]:
        if not self.project:
            return []
        found = self.gcloud("compute", "images", "list", "--no-standard-images",
                            f"--filter=labels.managed_by={label_value(self.manager)}") or []
        results = []
        for image in found:
            state = {"READY": "available", "PENDING": "pending"}.get(image.get("status", ""), image.get("status", "").lower())
            if state != "available" and not (include_pending and state == "pending"):
                continue
            labels = image.get("labels", {})
            disk = labels.get("image_disk_gb") or image.get("diskSizeGb", "")
            results.append({
                "id": self._image_ref(image["name"]),
                "name": labels.get("image_name", image["name"]),
                "hash": labels.get("image_hash", ""),
                "arch": labels.get("image_arch", "amd64"),
                "disk_gb": int(disk) if str(disk).isdigit() else None,
                "state": state,
                "created": image.get("creationTimestamp", ""),
                "provider": self.name,
            })
        return sorted(results, key=lambda r: r["created"], reverse=True)

    def resolve_image_info(self, ref: str) -> dict:
        if ref.startswith("projects/"):
            if not IMAGE_REF_RE.fullmatch(ref):
                raise RuntimeError(f"Invalid GCP image reference: {ref}")
            owned = [img for img in self.list_images() if img["id"] == ref]
            return owned[0] if owned else {"id": ref, "name": ref, "arch": "amd64", "disk_gb": None, "provider": self.name}
        matches = [img for img in self.list_images() if img["name"] == ref]
        if not matches:
            raise RuntimeError(f"Private GCP image not found: {ref} (run coder-gcp images)")
        return matches[0]

    def create_image(self, machine: Instance, *, image_name: str, image_hash: str,
                     arch: str, disk_gb: int = MIN_DISK_GB) -> dict:
        name = f"coder-{image_hash}-{int(time.time())}"
        labels = {"managed_by": label_value(self.manager), "image_name": image_name, "image_hash": image_hash,
                  "image_arch": arch, "image_disk_gb": str(disk_gb)}
        # gcloud waits for the image to become READY before returning.
        self.gcloud("compute", "images", "create", name, f"--source-disk={machine.raw['boot_disk']}",
                    f"--source-disk-zone={self.zone}", f"--storage-location={self.region}",
                    "--labels=" + dict_argument(labels))
        image = self.gcloud("compute", "images", "describe", name) or {}
        if image.get("status") != "READY":
            raise RuntimeError(f"GCP image {name} ended in state {image.get('status')}")
        return {"id": self._image_ref(name), "name": image_name, "hash": image_hash, "arch": arch,
                "disk_gb": disk_gb, "provider": self.name}

    def delete_image(self, ref: str) -> dict:
        matches = [img for img in self.list_images(include_pending=True) if img["id"] == ref or img["name"] == ref]
        if not matches:
            raise RuntimeError(f"Owned GCP image not found: {ref}")
        target = matches[0]
        self.gcloud("compute", "images", "delete", _basename(target["id"]))
        return target
