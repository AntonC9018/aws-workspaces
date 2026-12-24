import base64
import gzip
import json
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from coder_workspace import controller, images, unity
from coder_workspace.guests import WindowsGuest
from coder_workspace.providers import AwsProvider, Instance
from coder_workspace.providers.aws import controller_policy
from coder_workspace.providers.oci import OciProvider
from coder_workspace.settings import load as load_settings


def aws(ec2=None):
    session = Mock()
    session.client.return_value = ec2 or Mock()
    return AwsProvider(load_settings(Path("/nonexistent/config.json")), session=session)


def machine():
    return Instance(id="i-win", name="win", state="running", public_ip="1.2.3.4", instance_type="m7i-flex.large",
                    provider="aws", tags={}, raw={}, guest_os="windows")


def guest():
    return WindowsGuest(machine(), ["ssh"])


class LocalGuest(WindowsGuest):
    """Runs the guest's Python snippets on this machine instead of over SSH."""

    def ssh(self):
        return ["bash", "-c"]

    def command_line(self, argv):
        return shlex.join([sys.executable, *argv[1:]])


class WindowsGuestTests(unittest.TestCase):
    def test_guest_follows_the_platform_that_ec2_reports(self):
        ec2 = Mock()
        raw = {"InstanceId": "i-1", "State": {"Name": "running"}}
        ec2.describe_instances.side_effect = [
            {"Reservations": [{"Instances": [raw | {"Platform": "windows"}]}]},
            {"Reservations": [{"Instances": [raw]}]},
        ]
        provider = aws(ec2)
        self.assertEqual([controller.guest_for(provider.get_instance("i-1")).name for _ in range(2)], ["windows", "linux"])

    def test_command_line_carries_any_argument_past_cmd_and_powershell(self):
        argv = ["tool", "a b", 'q"uo\\te\\', "%PATH%", "ü ^&|<>$()", ""]
        line = guest().command_line(argv)
        encoded = line.split("b64decode('")[1].split("'")[0]
        self.assertEqual(json.loads(base64.b64decode(encoded)), argv)
        self.assertNotRegex(line, r"[%^&|<>$`!]")

    def test_directories_round_trip_as_archives(self):
        worker = LocalGuest(machine(), [])
        with tempfile.TemporaryDirectory() as directory:
            source, remote, target = (Path(directory) / name for name in ("source", "remote", "target"))
            (source / "dir with space").mkdir(parents=True)
            (source / "dir with space/ü.txt").write_text("content")
            remote.mkdir()
            target.mkdir()
            worker.upload(source, str(remote))
            worker.download(str(remote), target)
            self.assertEqual((target / "dir with space/ü.txt").read_text(), "content")
            with self.assertRaises(subprocess.CalledProcessError):
                worker.upload(source, "/dev/null/not-a-directory")

    def test_a_worker_without_the_job_helper_has_no_jobs(self):
        self.assertEqual(LocalGuest(machine(), []).active_jobs(), [])

    def test_repair_reapplies_the_published_bootstrap_with_current_helpers(self):
        config = {"bootstrap": "Write-Output hi", "ssh_public_key": "ssh-ed25519 AAAA",
                  "files": {"C:/coder/bin/workspace_lease.py": "old", "C:/coder/coder-agent.ps1": "agent"}}
        payload = base64.b64encode(gzip.compress(json.dumps(config).encode()))
        userdata = b"<powershell>\n$bytes = [Convert]::FromBase64String('" + payload + b"')\n</powershell>"
        with patch.object(WindowsGuest, "python") as python, patch.object(WindowsGuest, "remote") as remote:
            guest().repair_bootstrap(userdata, {"workspace-lease": "new", "workspace-job": "job"})
            with self.assertRaisesRegex(RuntimeError, "recreate the workspace"):
                guest().repair_bootstrap(b"<powershell></powershell>", {})
        written = json.loads(python.call_args.kwargs["input"])
        self.assertEqual(written["C:/coder/bootstrap.ps1"], "Write-Output hi")
        self.assertEqual(json.loads(written["C:/coder/bootstrap.json"])["files"], {
            "C:/coder/bin/workspace_lease.py": "new", "C:/coder/bin/workspace_job.py": "job",
            "C:/coder/coder-agent.ps1": "agent"})
        self.assertEqual(remote.call_args.args[0][-1], "C:/coder/bootstrap.ps1")

    def test_sanitizing_needs_no_connection_after_it_removes_the_ssh_key(self):
        with patch.object(WindowsGuest, "remote") as remote:
            guest().sanitize_for_image()
        remote.assert_called_once()
        self.assertIn("administrators_authorized_keys", remote.call_args.kwargs["input"])

    def test_user_data_fits_the_ec2_limit(self):
        assets = ROOT / "assets/coder"
        payload = {name: (assets / name).read_text()
                   for name in ("windows-bootstrap.ps1", "workspace_windows.py", "workspace_lease.py")}
        encoded = base64.b64encode(gzip.compress(json.dumps(payload).encode()))
        # The rest is Coder's agent script, the Git settings, the SSH key and the unpacking code.
        generated = 3000
        self.assertLess(len(encoded) + generated, 16384)


class WindowsProvisioningTests(unittest.TestCase):
    def create(self, **kwargs):
        with tempfile.TemporaryDirectory() as directory, patch.object(controller, "STATE", Path(directory)), \
                patch.object(controller, "api", side_effect=[
                    {"id": "template-1"}, {"latest_build": {"id": "build-1"}},
                    {"job": {"status": "succeeded"}}, [{"output": "done"}],
                ]) as api:
            controller.create_workspace(disk_gb=50, **kwargs)
        payload = api.call_args_list[1].args[1]
        return {item["name"]: item["value"] for item in payload["rich_parameter_values"]}

    def test_create_pins_the_newest_amazon_image(self):
        ec2 = Mock()
        ec2.describe_images.return_value = {"Images": [
            {"ImageId": "ami-old", "CreationDate": "2026-10-14T00:00:00Z"},
            {"ImageId": "ami-new", "CreationDate": "2026-12-09T00:00:00Z"},
        ]}
        provider = aws(ec2)
        parameters = self.create(provider=provider, name="win", guest_os="windows", instance_type="m7i-flex.large")
        self.assertEqual(parameters["os"], "windows")
        self.assertEqual(parameters["image_id"], "ami-new")
        self.assertEqual(ec2.describe_images.call_args.kwargs["Owners"], ["amazon"])

    def test_create_sets_every_template_parameter_so_coder_accepts_the_build(self):
        with tempfile.TemporaryDirectory() as directory:
            oci = OciProvider(load_settings(Path("/nonexistent/config.json")), state_dir=Path(directory), clients={})
            for provider, template in ((aws(), "coder-aws"), (oci, "coder-oci")):
                with self.subTest(provider=provider.name):
                    passed = set(self.create(provider=provider, name="lin", guest_os="linux",
                                             instance_type=provider.default_instance_type))
                    source = "".join((ROOT / "templates" / directory).read_text()
                                     for directory in ("shared/common.tf", template + "/main.tf"))
                    declared = set(re.findall(r'^data "coder_parameter" "(\w+)"', source, re.MULTILINE))
                    self.assertEqual(passed, declared)

    def test_create_rejects_a_system_the_provider_lacks(self):
        with tempfile.TemporaryDirectory() as directory:
            oci = OciProvider(load_settings(Path("/nonexistent/config.json")), state_dir=Path(directory), clients={})
            with self.assertRaisesRegex(RuntimeError, "OCI workers do not support windows"):
                controller.create_workspace(oci, "win", guest_os="windows", instance_type="a1-2c-12g",
                                            disk_gb=50, image_id="ocid1.image.demo")

    def test_rejects_sizes_that_cannot_run_windows(self):
        with self.assertRaisesRegex(RuntimeError, "m7i-flex.large"):
            controller.check_guest_size(WindowsGuest, "t3.small")
        self.assertEqual(controller.minimum_disk_gb(aws(), WindowsGuest), 50)

    def test_policy_allows_launching_only_amazon_images_besides_owned_ones(self):
        policy = controller_policy(load_settings(Path("/nonexistent/config.json")), "123",
                                   {"vpc": "vpc-1", "ids": ["subnet-1"]})
        launch_any = [item for item in policy["Statement"] if item["Action"] == "ec2:RunInstances"
                      and str(item["Resource"]).endswith("image/*")]
        self.assertTrue(launch_any)
        for statement in launch_any:
            self.assertIn("Condition", statement)

    def test_image_spec_separates_windows_from_linux(self):
        with tempfile.TemporaryDirectory() as directory:
            spec = Path(directory) / "demo.json"
            base = {"version": 1, "project": "demo", "commands": ["whoami"]}
            loaded = {}
            for guest_os in ("linux", "windows"):
                spec.write_text(json.dumps(base | {"os": guest_os}))
                loaded[guest_os] = images.load_spec(spec, default_disk_gb=30)
            self.assertNotEqual(loaded["linux"]["hash"], loaded["windows"]["hash"])
            self.assertEqual(loaded["windows"]["disk_gb"], 50)
            spec.write_text(json.dumps(base | {"os": "plan9"}))
            with self.assertRaisesRegex(ValueError, "linux, windows"):
                images.load_spec(spec)


class WindowsUnityTests(unittest.TestCase):
    def activate(self, *, login, signed_in=True):
        calls = []

        def run(_, args, **kwargs):
            calls.append(args)
            failed = args == ["auth", "status"] and not signed_in
            return subprocess.CompletedProcess(args, 3 if failed else 0, "", "You are not signed in.")

        with tempfile.TemporaryDirectory() as directory, \
                patch.object(WindowsGuest, "has_unity_cli", return_value=True), \
                patch.object(WindowsGuest, "unity", autospec=True, side_effect=run):
            bundle = Path(directory) / "auth-bundle.tar"
            bundle.write_bytes(b"session of a Linux worker")
            try:
                unity.activate_personal(guest(), Path(directory), login=login)
            finally:
                self.assertEqual(bundle.read_bytes(), b"session of a Linux worker")
        return [args[:2] for args in calls]

    def test_a_new_worker_needs_its_own_sign_in(self):
        with self.assertRaisesRegex(RuntimeError, "ask the user to sign in with:\n  coder-aws authorize-unity win --login"):
            self.activate(login=False, signed_in=False)

    def test_sign_in_stays_on_the_worker(self):
        self.assertEqual(self.activate(login=True), [["auth", "login"], ["license", "activate"], ["license", "status"]])

    def test_a_signed_in_worker_can_activate_again(self):
        self.assertEqual(self.activate(login=False), [["auth", "status"], ["license", "activate"], ["license", "status"]])


if __name__ == "__main__":
    unittest.main()
