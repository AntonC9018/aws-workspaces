import base64
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from coder_workspace import controller
from coder_workspace.providers import PROVIDERS, GcpProvider
from coder_workspace.providers.gcp import dict_argument, label_value
from coder_workspace.settings import load as load_settings


class FakeGcloud:
    """Records gcloud calls and answers them from (argument prefix -> response) pairs."""

    def __init__(self, responses=None):
        self.responses = list((responses or {}).items())
        self.calls = []

    def __call__(self, args):
        self.calls.append(args)
        for prefix, response in self.responses:
            if args[:len(prefix)] == list(prefix):
                if isinstance(response, Exception):
                    raise response
                return response
        return None

    def called(self, *prefix):
        return [call for call in self.calls if call[:len(prefix)] == list(prefix)]


def raw_instance(**overrides):
    raw = {
        "name": "coder-ws-1",
        "status": "RUNNING",
        "zone": "https://www.googleapis.com/compute/v1/projects/demo-project/zones/europe-west1-b",
        "machineType": ".../machineTypes/e2-small",
        "labels": {"managed_by": "coder-workspaces", "workspace_id": "ws-1", "owner_id": "owner-1",
                   "instance_size": "e2-small", "keep_workspace": "true"},
        "metadata": {"items": [
            {"key": "WorkspaceName", "value": "Smoke"},
            {"key": "WorkspaceId", "value": "ws-1"},
            {"key": "KeepWorkspace", "value": "false"},
            {"key": "LeaseExpiresAt", "value": "2099-01-01T00:00:00+00:00"},
            {"key": "ssh-keys", "value": "ubuntu:ssh-ed25519 AAAA"},
            {"key": "user-data-encoding", "value": "base64"},
            {"key": "user-data", "value": base64.b64encode(b"#cloud-config\n{}").decode()},
        ]},
        "networkInterfaces": [{"accessConfigs": [{"natIP": "34.1.2.3"}]}],
        "disks": [{"source": ".../zones/europe-west1-b/disks/coder-ws-1"}],
    }
    raw.update(overrides)
    return raw


class GcpProviderTests(unittest.TestCase):
    def setUp(self):
        self.settings = load_settings(Path("/nonexistent/coder-test/config.json")) | {"gcp_project": "demo-project"}
        self.directory = tempfile.TemporaryDirectory()
        self.state = Path(self.directory.name)

    def tearDown(self):
        self.directory.cleanup()

    def provider(self, responses=None, settings=None, infra=True):
        if infra:
            (self.state / "gcp-infra.json").write_text(json.dumps({"network": "coder-workspaces",
                "subnetwork": "projects/demo-project/regions/europe-west1/subnetworks/coder-workspaces",
                "budget": "billingAccounts/AAA/budgets/1"}))
        fake = FakeGcloud(responses)
        return GcpProvider(settings or self.settings, state_dir=self.state, runner=fake), fake

    def test_unconfigured_project_refuses_work_without_calling_gcloud(self):
        prov, fake = self.provider(settings=self.settings | {"gcp_project": ""}, infra=False)
        self.assertIn("gcp_project", prov.unavailable_reason())
        with self.assertRaisesRegex(RuntimeError, "not configured"):
            prov.assert_guard(instance_type="e2-small", check_create=True)
        self.assertEqual(prov.list_instances(), [])
        self.assertEqual(prov.list_images(), [])
        self.assertEqual(fake.calls, [])

    def test_guard_checks_size_disk_and_budget(self):
        prov, _ = self.provider()
        prov.assert_guard(instance_type="e2-standard-4", check_create=True, disk_gb=30)
        with self.assertRaisesRegex(RuntimeError, "Unsupported"):
            prov.assert_guard(instance_type="n2-standard-64")
        with self.assertRaisesRegex(RuntimeError, "30-100"):
            prov.assert_guard(instance_type="e2-small", disk_gb=200)
        (self.state / "gcp-infra.json").write_text(json.dumps({"network": "n", "subnetwork": "s"}))
        with self.assertRaisesRegex(RuntimeError, "budget"):
            prov.assert_guard(instance_type="e2-small", check_create=True)

    def test_instances_expose_controller_tags_from_labels_and_metadata(self):
        prov, fake = self.provider({("compute", "instances", "list"): [raw_instance()]})
        [machine] = prov.list_instances("owner-1")
        query = fake.called("compute", "instances", "list")[0]
        self.assertIn("--filter=labels.managed_by=coder-workspaces AND labels.owner_id=owner-1", query)
        self.assertIn("--zones=europe-west1-b", query)
        self.assertEqual(query[-2:], ["--project", "demo-project"])
        self.assertEqual((machine.id, machine.name, machine.state, machine.public_ip, machine.instance_type),
                         ("coder-ws-1", "Smoke", "running", "34.1.2.3", "e2-small"))
        self.assertTrue(machine.keep_workspace)  # the label wins over stale metadata
        self.assertEqual(machine.tags["OwnerId"], "owner-1")
        self.assertIsNotNone(machine.lease_expires_at)
        self.assertNotIn("ssh-keys", machine.tags)
        self.assertEqual(machine.raw["boot_disk"], "coder-ws-1")

    def test_stopped_instances_map_to_stopped(self):
        prov, _ = self.provider({("compute", "instances", "describe"): raw_instance(status="TERMINATED")})
        self.assertEqual(prov.get_instance("coder-ws-1").state, "stopped")

    def test_set_tags_updates_label_and_metadata_and_removes_empty_values(self):
        prov, fake = self.provider()
        machine = prov._to_instance(raw_instance())
        prov.set_tags(machine, {"KeepWorkspace": "false", "T3ThreadURL": "https://x.example/a,b", "StoppedSince": ""})
        self.assertIn("--update-labels=keep_workspace=false", fake.called("compute", "instances", "update")[0])
        metadata = [a for a in fake.called("compute", "instances", "add-metadata")[0] if a.startswith("--metadata=")][0]
        self.assertEqual(metadata, "--metadata=^|^KeepWorkspace=false|T3ThreadURL=https://x.example/a,b")
        self.assertIn("--keys=StoppedSince", fake.called("compute", "instances", "remove-metadata")[0])
        self.assertEqual(machine.tags["KeepWorkspace"], "false")
        self.assertNotIn("StoppedSince", machine.tags)

    def test_ssh_rule_follows_controller_address(self):
        rule = {"name": "coder-ws-1-ssh", "sourceRanges": ["1.1.1.1/32"]}
        prov, fake = self.provider({("compute", "firewall-rules", "list"): [rule]})
        machine = prov._to_instance(raw_instance())
        self.assertFalse(prov.ensure_ssh_access(machine, "1.1.1.1/32"))
        self.assertTrue(prov.ensure_ssh_access(machine, "2.2.2.2/32"))
        self.assertIn("--source-ranges=2.2.2.2/32", fake.called("compute", "firewall-rules", "update", "coder-ws-1-ssh")[0])

    def test_userdata_is_decoded_for_bootstrap_repair(self):
        prov, _ = self.provider()
        self.assertEqual(prov.read_userdata(prov._to_instance(raw_instance())), b"#cloud-config\n{}")

    def test_setup_requires_billing_and_creates_network_and_gross_cost_budget(self):
        prov, _ = self.provider({("billing", "projects", "describe"): {"billingEnabled": False}}, infra=False)
        with self.assertRaisesRegex(RuntimeError, "billing account"):
            prov.setup()
        prov, fake = self.provider({
            ("billing", "projects", "describe"): {"billingEnabled": True, "billingAccountName": "billingAccounts/AAA-BBB"},
            ("billing", "budgets", "create"): {"name": "billingAccounts/AAA-BBB/budgets/b1"},
        }, infra=False)
        prov.setup()
        self.assertTrue(fake.called("services", "enable", "compute.googleapis.com"))
        self.assertTrue(fake.called("compute", "networks", "create", "coder-workspaces"))
        self.assertTrue(fake.called("compute", "networks", "subnets", "create", "coder-workspaces"))
        budget = fake.called("billing", "budgets", "create")[0]
        for flag in ("--billing-account=AAA-BBB", "--budget-amount=10", "--filter-projects=projects/demo-project",
                     "--credit-types-treatment=exclude-all-credits", "--billing-project=demo-project"):
            self.assertIn(flag, budget)
        infra = json.loads((self.state / "gcp-infra.json").read_text())
        self.assertEqual(infra["budget"], "billingAccounts/AAA-BBB/budgets/b1")

    def test_setup_refuses_a_foreign_network(self):
        prov, _ = self.provider({
            ("billing", "projects", "describe"): {"billingEnabled": True, "billingAccountName": "billingAccounts/A"},
            ("compute", "networks", "list"): [{"name": "coder-workspaces", "description": "someone else"}],
        }, infra=False)
        with self.assertRaisesRegex(RuntimeError, "not managed"):
            prov.setup()

    def test_budget_failure_stops_setup(self):
        error = subprocess.CalledProcessError(1, ["gcloud"], stderr="PERMISSION_DENIED")
        prov, _ = self.provider({
            ("billing", "projects", "describe"): {"billingEnabled": True, "billingAccountName": "billingAccounts/A"},
            ("billing", "budgets", "list"): error,
        }, infra=False)
        with self.assertRaisesRegex(RuntimeError, "budget alert"):
            prov.setup()
        self.assertFalse((self.state / "gcp-infra.json").exists())

    def test_images_are_labelled_resolved_by_scoped_name_and_deleted(self):
        listed = [{"name": "coder-abc-1", "status": "READY", "creationTimestamp": "2026-12-01",
                   "labels": {"image_name": "demo-unity", "image_hash": "abc", "image_arch": "amd64",
                              "image_disk_gb": "80"}},
                  {"name": "coder-old-1", "status": "FAILED", "labels": {}}]
        prov, fake = self.provider({
            ("compute", "images", "list"): listed,
            ("compute", "images", "describe"): {"status": "READY"},
        })
        info = prov.resolve_image_info("demo-unity")
        self.assertEqual((info["id"], info["disk_gb"]), ("projects/demo-project/global/images/coder-abc-1", 80))
        with self.assertRaises(RuntimeError):
            prov.resolve_image_info("projects/bad")
        created = prov.create_image(prov._to_instance(raw_instance(status="TERMINATED")), image_name="demo-unity",
                                    image_hash="def", arch="amd64", disk_gb=40)
        command = fake.called("compute", "images", "create")[0]
        self.assertIn("--source-disk=coder-ws-1", command)
        self.assertIn("--labels=^|^managed_by=coder-workspaces|image_name=demo-unity|image_hash=def|"
                      "image_arch=amd64|image_disk_gb=40", command)
        self.assertTrue(created["id"].startswith("projects/demo-project/global/images/coder-def-"))
        prov.delete_image("demo-unity")
        self.assertTrue(fake.called("compute", "images", "delete", "coder-abc-1"))

    def test_terminate_removes_instance_disks_and_firewall(self):
        prov, fake = self.provider({("compute", "firewall-rules", "list"): [{"name": "coder-ws-1-ssh"}]})
        prov.terminate_instance(prov._to_instance(raw_instance()))
        self.assertIn("--delete-disks=all", fake.called("compute", "instances", "delete")[0])
        self.assertTrue(fake.called("compute", "firewall-rules", "delete", "coder-ws-1-ssh"))

    def test_helpers_respect_gcloud_syntax(self):
        self.assertEqual(label_value("Nix-Config_Coder"), "nix-config_coder")
        self.assertEqual(dict_argument({"a": "x|y"}), "^;^a=x|y")


class GcpRegistryTests(unittest.TestCase):
    def test_registry_builds_gcp_and_lists_it_only_after_setup(self):
        settings = load_settings(Path("/nonexistent/coder-test/config.json")) | {"gcp_project": "demo-project"}
        self.assertIs(PROVIDERS["gcp"], GcpProvider)
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(controller, "STATE", Path(directory)):
            self.assertIsInstance(controller.make_provider("gcp", settings), GcpProvider)
            self.assertEqual([p.name for p in controller.configured_providers(settings)], ["aws"])
            (Path(directory) / "gcp-infra.json").write_text("{}")
            self.assertEqual([p.name for p in controller.configured_providers(settings)], ["aws", "gcp"])

    def test_should_connect_covers_gcp_dashboard_starts(self):
        workspace = {"template_name": "gcp-private", "latest_build": {"id": "b1", "status": "running"}}
        self.assertTrue(controller.should_connect(workspace, {}))


if __name__ == "__main__":
    unittest.main()
