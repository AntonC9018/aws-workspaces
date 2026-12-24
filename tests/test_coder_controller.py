import datetime as dt
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import ANY, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from coder_workspace import controller
from coder_workspace.guests import LinuxGuest, linux
from coder_workspace.providers import AwsProvider, Instance
from coder_workspace.providers.aws import controller_policy
from coder_workspace.settings import load as load_settings


def workspace(status="running", build="build-1", template="aws-private", name="smoke"):
    return {"id": "workspace-1", "name": name, "template_name": template,
            "latest_build": {"id": build, "status": status}}


def inst(name="smoke", state="running", provider="aws", tags=None, public_ip="1.2.3.4", raw=None, id="i-owned"):
    return Instance(id=id, name=name, state=state, public_ip=public_ip,
                    instance_type="t3.small", provider=provider, tags=dict(tags or {}), raw=raw or {})


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.settings = load_settings(Path("/nonexistent/coder-test/config.json"))

    def test_project_registry_recovers_from_the_owned_instance_snapshot_tag(self):
        snapshot = "a" * 24
        machine = inst(tags={"SourceSnapshot": snapshot})
        plan = {"snapshot": snapshot, "projects": [{"name": "main", "destination": "src/main"}]}
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(controller, "STATE", Path(directory)), \
                patch.object(LinuxGuest, "remote", autospec=True, return_value=Mock(stdout=json.dumps(plan))):
            record = controller.project_record("smoke", machine)
        self.assertEqual(record["projects"]["main"], "/home/ubuntu/projects/snapshots/" + snapshot + "/src/main")

    def test_project_registry_rejects_a_different_instance(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(controller, "STATE", Path(directory)):
            path = Path(directory) / "manifests"
            path.mkdir()
            (path / "smoke.json").write_text(json.dumps({"instance_id": "i-other"}))
            with self.assertRaises(RuntimeError):
                controller.project_record("smoke", inst())

    def test_thread_origin_builds_a_real_environment_route(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / "userdata").mkdir()
            (home / "userdata/environment-id").write_text("environment-1")
            settings = self.settings | {"thread_base_url": "https://threads.example.com"}
            with patch.dict(controller.os.environ, {"T3CODE_HOME": directory}):
                origin = controller.thread_origin(settings, "thread-1")
            self.assertEqual(origin, {"t3_thread_id": "thread-1",
                "t3_thread_url": "https://threads.example.com/environment-1/thread-1"})

    def test_thread_origin_rejects_unsafe_urls_and_invalid_ids(self):
        for thread, url in [("../wrong", "https://example.com"),
                            ("thread-1", "javascript:alert(1)"),
                            ("thread-1", "https://user:password@example.com/thread"),
                            ("thread-1", "https://example.com/" + "x" * 256)]:
            with self.subTest(thread=thread, url=url), self.assertRaises(RuntimeError):
                controller.thread_origin(self.settings, thread, url)

    def test_coder_link_does_not_require_aws_access(self):
        with patch.object(controller, "api", return_value={"owner_name": "a user"}), \
                patch("builtins.print") as output:
            controller.show_links("smoke", self.settings, AwsProvider.filter_hint)
        self.assertIn("http://127.0.0.1:7080/@a%20user/smoke", output.call_args_list[0].args[0])

    def test_only_new_successful_owned_template_builds_connect(self):
        self.assertTrue(controller.should_connect(workspace(), {}))
        self.assertTrue(controller.should_connect(workspace(template="oci-private"), {}))
        self.assertFalse(controller.should_connect(workspace(), {"build": "build-1"}))
        self.assertTrue(controller.should_connect(workspace(), {"build": "build-1"}, bridge_alive=False))
        self.assertFalse(controller.should_connect(workspace(status="starting"), {}))
        self.assertFalse(controller.should_connect(workspace(template="other"), {}))

    def test_repeated_reconciliation_does_not_renew_idle_lease(self):
        from coder_workspace.providers import Provider
        prov = Mock(spec=Provider)
        prov.name = "aws"
        prov.template_name = "aws-private"
        prov.find_instance.return_value = inst(state="running")
        prov.list_instances.return_value = []
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(controller, "STATE", Path(directory)), \
                patch.object(controller, "api", side_effect=[
                    {"workspaces": [workspace()]}, {"id": "owner-1"},
                    {"workspaces": [workspace()]}, {"id": "owner-1"},
                ]), \
                patch.object(controller, "connect") as connect, \
                patch.object(controller.subprocess, "run", return_value=Mock(returncode=0)):
            controller.reconcile(self.settings, providers=[prov])
            controller.reconcile(self.settings, providers=[prov])
            connect.assert_called_once()

    def test_reconciliation_never_restarts_an_externally_stopped_worker(self):
        prov = Mock(name="aws")
        prov.name = "aws"
        prov.template_name = "aws-private"
        prov.find_instance.return_value = inst(state="stopped")
        prov.list_instances.return_value = []
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(controller, "STATE", Path(directory)), \
                patch.object(controller, "api", side_effect=[
                    {"workspaces": [workspace()]}, {"id": "owner-1"},
                ]), \
                patch.object(controller, "connect") as connect:
            controller.reconcile(self.settings, providers=[prov])
            connect.assert_not_called()

    def test_upgrade_applies_active_template_without_starting_worker(self):
        prov = Mock()
        prov.find_instance.return_value = inst(state="stopped")
        with patch.object(controller, "api", side_effect=[{"id": "owner-1"}, {"latest_build": {"job": {"status": "failed"}}}]), \
                patch.object(controller, "transition") as transition:
            controller.upgrade(prov, "smoke")
            transition.assert_called_once_with("smoke", "stop")

    def test_upgrade_rejects_running_worker_or_in_progress_build(self):
        for state, job in (("running", "succeeded"), ("stopped", "running")):
            prov = Mock()
            prov.find_instance.return_value = inst(state=state)
            with self.subTest(state=state, job=job), \
                    patch.object(controller, "api", side_effect=[{"id": "owner-1"}, {"latest_build": {"job": {"status": job}}}]), \
                    patch.object(controller, "transition") as transition:
                with self.assertRaises(RuntimeError):
                    controller.upgrade(prov, "smoke")
                transition.assert_not_called()

    def test_controller_can_terminate_only_owned_instances_without_iam_authority(self):
        policy = controller_policy(self.settings, "123456789012", {"vpc": "vpc-owned", "ids": ["subnet-owned"]})
        allowed = [a for s in policy["Statement"] if s["Effect"] == "Allow"
                   for a in (s["Action"] if isinstance(s["Action"], list) else [s["Action"]])]
        termination = [s for s in policy["Statement"]
                       if s["Effect"] == "Allow" and "ec2:TerminateInstances" in s["Action"]]
        self.assertEqual(len(termination), 1)
        self.assertEqual(termination[0]["Resource"], "arn:aws:ec2:eu-central-1:123456789012:instance/*")
        self.assertEqual(termination[0]["Condition"], {"StringEquals": {"ec2:ResourceTag/ManagedBy": "coder-workspaces"}})
        self.assertFalse(any(a.startswith("iam:") or a == "*" for a in allowed))
        self.assertNotIn("freetier:GetAccountPlanState", allowed)

    def test_aws_ensure_ssh_access_updates_stale_cidr(self):
        ec2 = Mock()
        ec2.describe_security_groups.return_value = {"SecurityGroups": [{
            "GroupId": "sg-123",
            "Tags": [{"Key": "ManagedBy", "Value": "coder-workspaces"}],
            "IpPermissions": [{"IpProtocol": "tcp", "FromPort": 22, "ToPort": 22,
                               "IpRanges": [{"CidrIp": "198.51.100.1/32"}]}],
        }]}
        session = Mock()
        session.client.return_value = ec2
        prov = AwsProvider(self.settings, session=session)
        machine = inst(raw={"SecurityGroups": [{"GroupId": "sg-123"}]})
        self.assertTrue(prov.ensure_ssh_access(machine, "203.0.113.9/32"))
        ec2.authorize_security_group_ingress.assert_called_once()
        ec2.revoke_security_group_ingress.assert_called_once()

    def test_aws_assert_guard_blocks_create_during_aws_guard_lockdown(self):
        with tempfile.TemporaryDirectory() as directory:
            lockdown_file = Path(directory) / "lockdown.json"
            lockdown_file.write_text("{}")
            prov = AwsProvider(self.settings, session=Mock())
            with patch("coder_workspace.providers.aws.AWS_GUARD_LOCKDOWN", lockdown_file):
                with self.assertRaises(RuntimeError) as ctx:
                    prov.assert_guard(check_create=True)
            self.assertIn("lockdown", str(ctx.exception))

    def test_delete_refuses_running_job_unless_forced_and_cleans_local_state(self):
        prov = Mock()
        prov.name = "aws"
        prov.list_instances.return_value = [inst(state="running")]
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(controller, "STATE", Path(directory)), \
                patch.object(controller, "api", side_effect=[{"id": "owner-1"}, {"id": "ws-1"}]), \
                patch.object(controller, "ensure_controller_ssh"), \
                patch.object(LinuxGuest, "active_jobs", return_value=["coder-job-abc.service"]):
            with self.assertRaises(RuntimeError):
                controller.delete_workspace(prov, "smoke", force=False)
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            (state / "manifests").mkdir()
            (state / "manifests/smoke.json").write_text("{}")
            (state / "smoke-build.log").write_text("log")
            with patch.object(controller, "STATE", state), \
                    patch.object(controller, "api", side_effect=[{"id": "owner-1"}, {"id": "ws-1"}]), \
                    patch.object(controller, "run") as run_mock, \
                    patch.object(controller.subprocess, "run"):
                controller.delete_workspace(prov, "smoke", force=True)
            run_mock.assert_called_once_with(["coder", "delete", "smoke", "--yes"])
            self.assertFalse((state / "manifests/smoke.json").exists())
            self.assertFalse((state / "smoke-build.log").exists())

    def test_gc_stops_expired_marks_stopped_and_deletes_stale_non_kept_workspaces(self):
        now = dt.datetime.now(dt.timezone.utc)
        old_stop = (now - dt.timedelta(hours=30)).isoformat()
        expired_running = inst(id="i-1", name="run-exp", state="running", tags={"LeaseExpiresAt": "2020-01-01T00:00:00+00:00"})
        fresh_stopped = inst(id="i-2", name="stop-new", state="stopped", tags={})
        stale_stopped = inst(id="i-3", name="stop-old", state="stopped", tags={"StoppedSince": old_stop})
        kept_stopped = inst(id="i-4", name="stop-keep", state="stopped", tags={"StoppedSince": old_stop, "KeepWorkspace": "true"})
        prov = Mock()
        prov.name = "oci"
        prov.template_name = "oci-private"
        prov.list_instances.return_value = [expired_running, fresh_stopped, stale_stopped, kept_stopped]
        prov.get_instance.side_effect = lambda iid: next(
            i for i in [expired_running, fresh_stopped, stale_stopped, kept_stopped] if i.id == iid
        )
        ws_list = {"workspaces": [
            workspace(name="stop-old", template="oci-private"),
            workspace(name="stop-keep", template="oci-private"),
        ]}
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(controller, "STATE", Path(directory)), \
                patch.object(controller, "api", side_effect=[{"id": "owner-1"}, ws_list]), \
                patch.object(controller, "run") as run_mock, \
                patch.object(controller, "notify") as notify_mock, \
                patch.object(controller.subprocess, "run"):
            result = controller.gc_workspaces([prov], self.settings)
        self.assertEqual(result["stopped"], ["oci:run-exp"])
        self.assertEqual(result["marked"], ["oci:stop-new"])
        self.assertEqual(result["deleted"], ["oci:stop-old"])
        prov.stop_instance.assert_called_once_with(expired_running)
        prov.set_tags.assert_called_once()
        run_mock.assert_called_once_with(["coder", "delete", "stop-old", "--yes"])
        notify_mock.assert_called_once()

    def test_gc_does_not_delete_other_provider_workspace_on_name_collision(self):
        old_stop = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=30)).isoformat()
        aws_orphan = inst(name="dev", state="stopped", tags={"StoppedSince": old_stop})
        prov = Mock()
        prov.name = "aws"
        prov.template_name = "aws-private"
        prov.list_instances.return_value = [aws_orphan]
        prov.get_instance.return_value = aws_orphan
        ws_list = {"workspaces": [workspace(name="dev", template="oci-private")]}
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(controller, "STATE", Path(directory)), \
                patch.object(controller, "api", side_effect=[{"id": "owner-1"}, ws_list]), \
                patch.object(controller, "run") as run_mock:
            result = controller.gc_workspaces([prov], self.settings)
        self.assertEqual(result["deleted"], [])
        run_mock.assert_not_called()

    def test_reconcile_skips_bake_builders_and_runs_gc_despite_connect_error(self):
        from coder_workspace.providers import Provider
        prov = Mock(spec=Provider)
        prov.name = "oci"
        prov.template_name = "oci-private"
        prov.find_instance.side_effect = RuntimeError("missing instance")
        prov.list_instances.return_value = []
        ws_list = {"workspaces": [
            workspace(name="bake-deadbeef-1234", template="oci-private"),
            workspace(name="broken-ws", template="oci-private"),
        ]}
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(controller, "STATE", Path(directory)), \
                patch.object(controller, "api", side_effect=[ws_list, {"id": "owner-1"}]), \
                patch.object(controller, "gc_workspaces") as gc_mock:
            controller.reconcile(self.settings, providers=[prov])
        prov.find_instance.assert_called_once_with("broken-ws", "owner-1")
        gc_mock.assert_called_once()

    def test_wait_for_job_returns_exit_code_when_job_completes(self):
        prov = Mock()
        machine = inst(state="running")
        with patch.object(controller, "ensure_controller_ssh"), \
                patch.object(LinuxGuest, "active_jobs", side_effect=[["coder-job-1"], []]), \
                patch.object(controller, "read_job_logs", return_value=({"job": "coder-job-1", "exit_status": 0}, "ok\n")), \
                patch.object(controller.time, "sleep"):
            code = controller.wait_for_job(prov, "smoke", machine, job_id="coder-job-1.service", poll=1)
        self.assertEqual(code, 0)

    def test_reconcile_dropped_bridge_uses_lightweight_reconnect_without_touching_leases(self):
        from coder_workspace.providers import Provider
        prov = Mock(spec=Provider)
        prov.name = "oci"
        prov.template_name = "oci-private"
        machine = inst(state="running", provider="oci")
        prov.find_instance.return_value = machine
        prov.list_instances.return_value = []
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            (state / "dashboard-builds.json").write_text(json.dumps({
                "workspace-1": {"build": "build-1", "instance": machine.id, "provider": "oci"},
            }))
            with patch.object(controller, "STATE", state), \
                    patch.object(controller, "api", side_effect=[
                        {"workspaces": [workspace(template="oci-private")]}, {"id": "owner-1"},
                    ]), \
                    patch.object(controller, "bridge_state", return_value="inactive"), \
                    patch.object(controller, "connect") as connect_mock, \
                    patch.object(controller, "reconnect_bridge") as reconnect_mock, \
                    patch.object(controller, "renew") as renew_mock, \
                    patch.object(controller, "repair_bootstrap") as repair_mock:
                controller.reconcile(self.settings, providers=[prov])
            connect_mock.assert_not_called()
            reconnect_mock.assert_called_once_with(prov, machine)
            renew_mock.assert_not_called()
            repair_mock.assert_not_called()

    def test_reconnect_bridge_respects_activating_restart_unless_ip_or_target_changed(self):
        prov = Mock()
        machine = inst(state="running", public_ip="203.0.113.10")
        with patch.object(controller, "ensure_controller_ssh", return_value=False), \
                patch.object(controller, "bridge_state", return_value="activating"), \
                patch.object(controller, "bridge_target_ip", return_value="203.0.113.10"), \
                patch.object(controller, "start_bridge") as start_mock, \
                patch.object(LinuxGuest, "release_bridge_port") as release_mock, \
                patch.object(controller, "renew") as renew_mock:
            controller.reconnect_bridge(prov, machine)
        release_mock.assert_called_once_with()
        start_mock.assert_not_called()
        renew_mock.assert_not_called()
        # Stale target IP in existing bridge must force a restart even while activating/active.
        for state in ("active", "activating"):
            with self.subTest(state=state), \
                    patch.object(controller, "ensure_controller_ssh", return_value=False), \
                    patch.object(controller, "bridge_state", return_value=state), \
                    patch.object(controller, "bridge_target_ip", return_value="198.51.100.2"), \
                    patch.object(controller, "start_bridge") as start_mock:
                controller.reconnect_bridge(prov, machine)
            start_mock.assert_called_once_with(machine)
        with patch.object(controller, "ensure_controller_ssh", return_value=True), \
                patch.object(controller, "bridge_state", return_value="activating"), \
                patch.object(controller, "bridge_target_ip", return_value="203.0.113.10"), \
                patch.object(controller, "start_bridge") as start_mock:
            controller.reconnect_bridge(prov, machine)
        start_mock.assert_called_once_with(machine)

    def test_failed_create_reports_the_build_log(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(controller, "STATE", Path(directory)), \
                patch.object(controller, "api", side_effect=[
                    {"id": "template-1"}, {"latest_build": {"id": "build-1"}},
                    {"job": {"status": "failed", "error": "terraform apply: exit status 1"}},
                    [{"output": "VcpuLimitExceeded"}],
                ]):
            with self.assertRaisesRegex(RuntimeError, "(?s)exit status 1.*VcpuLimitExceeded"):
                controller.create_workspace(controller.make_provider("aws", self.settings), "smoke",
                                            guest_os="linux", instance_type="t3.small", disk_gb=30)

    def test_static_controller_key_is_read_without_starting_the_aws_cli(self):
        from coder_workspace.providers import aws as aws_provider
        with tempfile.TemporaryDirectory() as directory:
            auth = Path(directory) / "credentials"
            auth.write_text("[coder-workspaces]\naws_access_key_id = id\naws_secret_access_key = secret\n")
            with patch.object(aws_provider, "AUTH_FILE", auth), patch.object(aws_provider, "_run") as cli:
                credentials = aws_provider.AwsProvider(self.settings).session.get_credentials()
        cli.assert_not_called()
        self.assertEqual((credentials.access_key, credentials.secret_key), ("id", "secret"))

    def test_bridge_state_and_target_ip_parse_systemctl_output(self):
        with patch.object(controller.subprocess, "run", return_value=Mock(returncode=0, stdout="active\n")):
            self.assertEqual(controller.bridge_state({"instance": "i-owned"}), "active")
        with patch.object(controller.subprocess, "run", return_value=Mock(returncode=3, stdout="activating\n")):
            self.assertEqual(controller.bridge_state({"instance": "i-owned"}), "activating")
        with patch.object(controller.subprocess, "run", return_value=Mock(returncode=3, stdout="failed\n")):
            self.assertEqual(controller.bridge_state({"instance": "i-owned"}), "inactive")
        with patch.object(controller.subprocess, "run",
                          return_value=Mock(returncode=0, stdout="Coder bridge i-owned 1.2.3.4\n")):
            self.assertEqual(controller.bridge_target_ip("i-owned"), "1.2.3.4")

    def test_connect_replaces_stale_ip_bridge_even_with_restart_bridge_false(self):
        from coder_workspace.providers import Provider
        prov = Mock(spec=Provider)
        prov.name = "aws"
        now = dt.datetime.now(dt.timezone.utc)
        machine = inst(state="running", public_ip="203.0.113.55",
                       tags={"LeaseExpiresAt": (now + dt.timedelta(seconds=900)).isoformat()})
        prov.find_instance.return_value = machine
        prov.get_instance.return_value = machine
        lease_json = json.dumps({"until": 1300, "remaining": 300.0, "idle_until": 1300, "leases": {}})
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(controller, "STATE", Path(directory)), \
                patch.object(controller, "api", return_value={"id": "owner-1"}), \
                patch.object(controller, "ensure_controller_ssh", return_value=False), \
                patch.object(controller, "bridge_state", return_value="active"), \
                patch.object(controller, "bridge_target_ip", return_value="198.51.100.1"), \
                patch.object(controller, "start_bridge") as start_mock, \
                patch.object(LinuxGuest, "active_jobs", return_value=[]), \
                patch.object(controller, "repair_bootstrap"), \
                patch.object(controller, "remember_bridge"), \
                patch.object(LinuxGuest, "remote", autospec=True, return_value=Mock(stdout=lease_json)), \
                patch.object(controller.subprocess, "run", return_value=Mock(returncode=0, stdout="", stderr="")):
            controller.connect(prov, "smoke", wait_timeout=5, restart_bridge=False)
        start_mock.assert_called_once_with(machine)

    def test_connect_does_not_renew_cloud_lease_when_ssh_times_out(self):
        prov = Mock()
        prov.name = "oci"
        machine = inst(state="running", provider="oci")
        prov.find_instance.return_value = machine
        prov.get_instance.return_value = machine
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(controller, "STATE", Path(directory)), \
                patch.object(controller, "api", return_value={"id": "owner-1"}), \
                patch.object(controller, "ensure_controller_ssh", return_value=False), \
                patch.object(controller, "start_bridge"), \
                patch.object(controller, "renew") as renew_mock, \
                patch.object(controller.subprocess, "run", return_value=Mock(returncode=255, stdout="", stderr="Connection timed out")), \
                patch.object(controller.time, "sleep"):
            with self.assertRaises(RuntimeError):
                controller.connect(prov, "smoke", wait_timeout=1)
        renew_mock.assert_not_called()

    def test_connect_releases_boot_lease_and_caps_cloud_deadline_against_guest_inflation(self):
        from coder_workspace.providers import Provider
        now = dt.datetime.now(dt.timezone.utc)
        cases = (
            # (existing_cloud_sec, guest_remaining_sec, min_expected_sec, max_expected_sec)
            (900, 300.0, 355, 365),
            (3600, 2400.0, 2455, 2465),
            # Malicious or clock-skewed guest reporting 1 year cannot extend cloud LeaseExpiresAt past existing.
            (900, 31536000.0, 895, 905),
        )
        for existing_sec, remaining, lo, hi in cases:
            with self.subTest(existing_sec=existing_sec, remaining=remaining):
                prov = Mock(spec=Provider)
                prov.name = "oci"
                machine = inst(state="running", provider="oci",
                               tags={"LeaseExpiresAt": (now + dt.timedelta(seconds=existing_sec)).isoformat()})
                prov.find_instance.return_value = machine
                prov.get_instance.return_value = machine
                lease_json = json.dumps({"until": 1000 + remaining, "remaining": remaining, "idle_until": 1300, "leases": {}})
                with tempfile.TemporaryDirectory() as directory, \
                        patch.object(controller, "STATE", Path(directory)), \
                        patch.object(controller, "api", return_value={"id": "owner-1"}), \
                        patch.object(controller, "ensure_controller_ssh", return_value=False), \
                        patch.object(controller, "start_bridge"), \
                        patch.object(LinuxGuest, "active_jobs", return_value=[]), \
                        patch.object(controller, "repair_bootstrap"), \
                        patch.object(controller, "remember_bridge"), \
                        patch.object(LinuxGuest, "remote", autospec=True, return_value=Mock(stdout=lease_json)) as remote_mock, \
                        patch.object(controller.subprocess, "run", return_value=Mock(returncode=0, stdout="", stderr="")) as sub_mock:
                    controller.connect(prov, "smoke", wait_timeout=5)
                self.assertIn("cloud-init status", sub_mock.call_args.args[0][-1])
                remote_mock.assert_called_once_with(
                    ANY, ["sudo", "/usr/local/bin/workspace-lease", "release", "--owner", "boot", "--json"],
                    capture_output=True,
                )
                tags = prov.set_tags.call_args.args[1]
                written = dt.datetime.fromisoformat(tags["LeaseExpiresAt"])
                delta = (written - now).total_seconds()
                self.assertGreaterEqual(delta, lo)
                self.assertLessEqual(delta, hi)

    def test_guest_lease_upgrades_helpers_only_on_exit_code_2(self):
        import subprocess
        prov = Mock()
        prov.template_env_var = "CODER_OCI_TEMPLATE"
        machine = inst(state="running", provider="oci")
        err2 = subprocess.CalledProcessError(2, ["ssh"])
        ok = Mock(stdout=json.dumps({"until": 1300, "remaining": 300.0}))
        with patch.object(LinuxGuest, "remote", autospec=True, side_effect=[err2, ok]) as remote_mock, \
                patch.object(controller, "install_worker_helpers", return_value=True) as upgrade_mock:
            result = controller.guest_lease(prov, machine, ["release", "--owner", "boot"], capture_json=True)
        upgrade_mock.assert_called_once_with(prov, machine)
        self.assertEqual(remote_mock.call_count, 2)
        self.assertEqual(result["remaining"], 300.0)
        # Non-2 exit codes must not trigger helper reinstall.
        with patch.object(LinuxGuest, "remote", autospec=True, side_effect=subprocess.CalledProcessError(255, ["ssh"])), \
                patch.object(controller, "install_worker_helpers") as upgrade_mock:
            with self.assertRaises(subprocess.CalledProcessError):
                controller.guest_lease(prov, machine, ["release", "--owner", "boot"], capture_json=True)
        upgrade_mock.assert_not_called()

    def test_scoped_lease_exception_and_release_warning_paths(self):
        prov = Mock()
        machine = inst(state="running")
        # Body raises and release succeeds -> original error propagates and release runs.
        with patch.object(controller, "acquire_lease") as acq, \
                patch.object(controller, "release_lease") as rel:
            with self.assertRaisesRegex(RuntimeError, "body failed"):
                with controller.scoped_lease(prov, machine, 600, "op:test"):
                    raise RuntimeError("body failed")
            acq.assert_called_once()
            rel.assert_called_once()
        # Body raises and release also fails -> original body error is not masked.
        with patch.object(controller, "acquire_lease"), \
                patch.object(controller, "release_lease", side_effect=RuntimeError("ssh dead")):
            with self.assertRaisesRegex(RuntimeError, "body failed"):
                with controller.scoped_lease(prov, machine, 600, "op:test"):
                    raise RuntimeError("body failed")
        # Body succeeds and release fails -> warn to stderr without failing the completed operation.
        with patch.object(controller, "acquire_lease"), \
                patch.object(controller, "release_lease", side_effect=RuntimeError("ssh blip")), \
                patch("sys.stderr") as stderr_mock:
            with controller.scoped_lease(prov, machine, 600, "op:test"):
                pass
            stderr_mock.write.assert_called()

    def test_run_rollback_retains_lease_when_unit_started_or_state_unknown(self):
        import subprocess
        prov = Mock()
        prov.name = "oci"
        machine = inst(state="running", provider="oci")
        prov.find_instance.return_value = machine
        for check_effect, should_release in (
            ([[], []], True),                                 # Confirmed unit did not start
            ([[], ["coder-job-deadbeef1234"]], False),  # Unit started before SSH dropped
            ([[], RuntimeError("ssh down")], False),          # Launch state unknown
        ):
            with self.subTest(should_release=should_release), tempfile.TemporaryDirectory() as directory:
                with patch.object(controller, "STATE", Path(directory)), \
                        patch.object(controller, "load_settings", return_value=self.settings), \
                        patch.object(controller, "make_provider", return_value=prov), \
                        patch.object(controller, "api", return_value={"id": "owner-1"}), \
                        patch.object(controller, "ensure_controller_ssh"), \
                        patch.object(LinuxGuest, "active_jobs", side_effect=check_effect), \
                        patch.object(controller, "acquire_lease") as acq_mock, \
                        patch.object(controller, "release_lease") as rel_mock, \
                        patch.object(LinuxGuest, "remote", autospec=True, side_effect=subprocess.CalledProcessError(255, ["ssh"])), \
                        patch.object(controller.uuid, "uuid4", return_value=Mock(hex="deadbeef12345678")), \
                        patch("sys.argv", ["coder-oci", "run", "smoke", "--timeout", "1200", "--", "true"]):
                    with self.assertRaises(subprocess.CalledProcessError):
                        controller.main(default_provider="oci", prog="coder-oci")
                acq_mock.assert_called_once_with(prov, machine, 1500, owner="job:coder-job-deadbeef1234")
                if should_release:
                    rel_mock.assert_called_once_with(prov, machine, owner="job:coder-job-deadbeef1234")
                else:
                    rel_mock.assert_not_called()

    def test_extend_acquires_lease_first_and_releases_if_job_already_finished(self):
        prov = Mock()
        prov.name = "oci"
        machine = inst(state="running", provider="oci")
        prov.find_instance.return_value = machine
        call_order = []
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(controller, "STATE", Path(directory)), \
                patch.object(controller, "load_settings", return_value=self.settings), \
                patch.object(controller, "make_provider", return_value=prov), \
                patch.object(controller, "api", return_value={"id": "owner-1"}), \
                patch.object(controller, "ensure_controller_ssh"), \
                patch.object(LinuxGuest, "active_jobs", side_effect=[["coder-job-1"], []]), \
                patch.object(controller, "acquire_lease", side_effect=lambda *a, **kw: call_order.append("acquire")), \
                patch.object(LinuxGuest, "remote", autospec=True, side_effect=lambda *a, **kw: call_order.append("extend")), \
                patch.object(controller, "release_lease", side_effect=lambda *a, **kw: call_order.append("release")), \
                patch("sys.argv", ["coder-oci", "extend", "smoke", "--timeout", "900"]):
            with self.assertRaisesRegex(RuntimeError, "finished before extend completed"):
                controller.main(default_provider="oci", prog="coder-oci")
        self.assertEqual(call_order, ["acquire", "extend", "release"])

    def test_disabled_oci_allows_only_cleanup_actions(self):
        from coder_workspace.providers import OciProvider
        settings = self.settings | {"oci_enabled": "false"}
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(controller, "STATE", Path(directory)), \
                patch.object(controller, "load_settings", return_value=settings), \
                patch.object(controller, "list_workspaces") as list_mock:
            for argv in (["create", "smoke"], ["resume", "smoke"], ["setup"], ["run", "smoke", "--", "true"]):
                with self.subTest(argv=argv), patch("sys.argv", ["coder-oci"] + argv):
                    with self.assertRaisesRegex(RuntimeError, "OCI workers are disabled"):
                        controller.main(default_provider="oci", prog="coder-oci")
            with patch("sys.argv", ["coder-oci", "list"]):
                self.assertEqual(controller.main(default_provider="oci", prog="coder-oci"), 0)
        self.assertIsInstance(list_mock.call_args.args[0][0], OciProvider)

    def test_reconcile_stops_bridge_when_guard_stops_instance(self):
        from coder_workspace.providers import Provider
        prov = Mock(spec=Provider)
        prov.name = "oci"
        prov.template_name = "oci-private"
        machine = inst(state="running", provider="oci", tags={"InstanceSize": "e5-4c-16g"})
        prov.find_instance.return_value = machine
        prov.list_instances.return_value = []
        prov.assert_guard.side_effect = RuntimeError("trial cutoff reached")
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(controller, "STATE", Path(directory)), \
                patch.object(controller, "api", side_effect=[
                    {"workspaces": [workspace(template="oci-private")]}, {"id": "owner-1"},
                ]), \
                patch.object(controller.subprocess, "run") as sub_run:
            controller.reconcile(self.settings, providers=[prov])
        prov.stop_instance.assert_called_once_with(machine)
        stop_calls = [c.args[0] for c in sub_run.call_args_list if c.args[0][:3] == ["systemctl", "--user", "stop"]]
        self.assertEqual(stop_calls, [["systemctl", "--user", "stop", controller.bridge_unit(machine.id)]])

    def test_active_jobs_includes_activating_and_deactivating_by_default(self):
        machine = inst(state="running")
        with patch.object(LinuxGuest, "remote", autospec=True, return_value=Mock(stdout="coder-job-1.service loaded deactivating\n")) as remote_mock:
            guest = controller.guest_for(machine)
            self.assertEqual(guest.active_jobs(), ["coder-job-1"])
            self.assertIn("--state=activating,running,deactivating", remote_mock.call_args.args[1])
            guest.active_jobs(include_finishing=False)
            self.assertIn("--state=activating,running", remote_mock.call_args.args[1])

    def test_sync_projects_uses_scoped_lease_and_preserves_longer_hold(self):
        from coder_workspace.providers import Provider
        prov = Mock(spec=Provider)
        prov.name = "oci"
        now = dt.datetime.now(dt.timezone.utc)
        machine = inst(state="running", provider="oci",
                       tags={"LeaseExpiresAt": (now + dt.timedelta(seconds=3600)).isoformat()})
        prov.get_instance.return_value = machine
        fake_lib = Mock()
        fake_lib.pack.return_value = {"snapshot": "a" * 24, "projects": [{"name": "main"}]}
        release_json = json.dumps({"until": 4600, "remaining": 3500.0, "idle_until": 1400, "leases": {"hold": 4600}})
        def fake_remote(_machine, cmd, **_kwargs):
            if cmd[:3] == ["sudo", "/usr/local/bin/workspace-lease", "release"]:
                return Mock(stdout=release_json)
            if cmd[:2] == ["python3", "-c"]:
                return Mock(stdout="/home/ubuntu/.cache/coder-transfers/input-1\n")
            if cmd[:2] == ["/usr/local/bin/workspace-transfer", "prepare"]:
                return Mock(stdout=json.dumps({"main": "/home/ubuntu/projects/snapshots/" + "a" * 24 + "/main"}))
            return Mock(stdout="")
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(controller, "STATE", Path(directory)), \
                patch.object(controller, "transfer_library", return_value=fake_lib), \
                patch.object(controller, "ensure_controller_ssh"), \
                patch.object(LinuxGuest, "active_jobs", return_value=[]), \
                patch.object(controller, "renew") as renew_mock, \
                patch.object(LinuxGuest, "remote", autospec=True, side_effect=fake_remote) as remote_mock, \
                patch.object(linux, "run"), \
                patch.object(controller.subprocess, "run", return_value=Mock(returncode=0)):
            controller.sync_projects(prov, "smoke", machine, "manifest.json")
        lease_cmds = [c.args[1] for c in remote_mock.call_args_list if c.args[1][:2] == ["sudo", "/usr/local/bin/workspace-lease"]]
        self.assertEqual(len(lease_cmds), 2)
        self.assertEqual(lease_cmds[0][2:5], ["hold", "900", "--owner"])
        self.assertTrue(lease_cmds[0][5].startswith("op:sync-"))
        self.assertEqual(lease_cmds[1][2:5], ["release", "--owner", lease_cmds[0][5]])
        renew_mock.assert_called_once_with(prov, machine, 900, preserve=True)
        # Release syncs cloud LeaseExpiresAt via set_tags while preserving the ~3500s hold.
        lease_updates = [c.args[1]["LeaseExpiresAt"] for c in prov.set_tags.call_args_list if "LeaseExpiresAt" in c.args[1]]
        self.assertEqual(len(lease_updates), 1)
        delta = (dt.datetime.fromisoformat(lease_updates[0]) - now).total_seconds()
        self.assertGreaterEqual(delta, 3550)
        self.assertLessEqual(delta, 3565)

    def test_repair_bootstrap_installs_helpers_without_downgrade_and_fails_closed_if_missing(self):
        import gzip
        cloud_cfg = {
            "write_files": [
                {"path": "/usr/local/bin/workspace-lease", "permissions": "0755", "content": "# old lease\n"},
                {"path": "/var/lib/cloud/scripts/per-boot/coder-lease", "permissions": "0755",
                 "content": "#!/bin/sh\n/usr/local/bin/workspace-lease hold 600\n"},
            ],
            "runcmd": ["/usr/local/bin/workspace-lease hold 600"],
        }
        userdata = gzip.compress(("#cloud-config\n" + json.dumps(cloud_cfg)).encode())
        prov = Mock()
        prov.name = "oci"
        prov.template_env_var = "CODER_OCI_TEMPLATE"
        prov.read_userdata.return_value = userdata
        machine = inst(state="running", provider="oci")
        with tempfile.TemporaryDirectory() as directory:
            tpl = Path(directory)
            for filename, _ in LinuxGuest.helpers:
                (tpl / filename).write_text(f"# new {filename}\n")
            with patch.dict(controller.os.environ, {"CODER_OCI_TEMPLATE": directory}), \
                    patch.object(LinuxGuest, "remote", autospec=True) as remote_mock:
                controller.repair_bootstrap(prov, machine)
        remote_mock.assert_called_once()
        script = remote_mock.call_args.args[1][3]
        payload = json.loads(remote_mock.call_args.kwargs["input"])
        self.assertEqual(set(payload["helpers"].keys()), {t for _, t in LinuxGuest.helpers})
        self.assertIn("coder-lease-boot.service", script)
        self.assertIn("if str(path) in helper_paths:", script)
        self.assertLess(script.index("for target, content in helpers.items():"), script.index('for command in config["runcmd"]:'))
        # Missing helpers must raise rather than downgrading.
        with patch.object(controller, "load_worker_helpers", return_value={}):
            with self.assertRaises(RuntimeError):
                controller.repair_bootstrap(prov, machine)

    def test_fetch_projects_updates_worker_helpers_and_verifies_without_checkouts(self):
        from coder_workspace.providers import Provider
        prov = Mock(spec=Provider)
        prov.name = "oci"
        machine = inst(state="running", provider="oci")
        snapshot = "b" * 24
        stage = "/home/ubuntu/.cache/coder-transfers/result-1"
        fake_lib = Mock()
        def fake_remote(_machine, cmd, **_kwargs):
            if cmd == ["/usr/local/bin/workspace-transfer", "collect", snapshot]:
                return Mock(stdout=json.dumps(stage))
            return Mock(stdout="")
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            manifests = state / "manifests"
            manifests.mkdir()
            (manifests / "smoke.json").write_text(json.dumps({
                "manifest": {"snapshot": snapshot, "projects": [{"name": "main"}]},
                "instance_id": machine.id,
            }))
            with patch.object(controller, "STATE", state), \
                    patch.object(controller, "install_worker_helpers", return_value=True) as install_mock, \
                    patch.object(controller, "transfer_library", return_value=fake_lib), \
                    patch.object(LinuxGuest, "remote", autospec=True, side_effect=fake_remote) as remote_mock, \
                    patch.object(linux, "run") as run_mock:
                controller.fetch_projects(prov, "smoke", machine)
            install_mock.assert_called_once_with(prov, machine)
            remote_cmds = [c.args[1] for c in remote_mock.call_args_list]
            self.assertEqual(remote_cmds, [
                ["/usr/local/bin/workspace-transfer", "collect", snapshot],
                ["/usr/local/bin/workspace-transfer", "cleanup", stage],
            ])
            run_mock.assert_called_once()
            self.assertEqual(run_mock.call_args.args[0][0], "rsync")
            fake_lib.restore.assert_called_once()
            target = fake_lib.restore.call_args.args[0]
            self.assertTrue((target / "retrieved.json").is_file())

    def test_templates_and_bootstrap_exclude_coder_services_from_needrestart(self):
        import gzip
        root = Path(__file__).resolve().parents[1]
        for rel in ("templates/coder-aws/linux.tf", "templates/coder-oci/main.tf"):
            content = (root / rel).read_text()
            self.assertIn("/etc/needrestart/conf.d/90-coder-workspace.conf", content)
            self.assertIn("override_rc", content)
            self.assertIn("coder-job-", content)
            self.assertIn("coder-workspace", content)
        # repair_bootstrap and install_worker_helpers also deploy the needrestart exclusion on existing workers.
        cloud_cfg = {"write_files": [], "runcmd": []}
        userdata = gzip.compress(("#cloud-config\n" + json.dumps(cloud_cfg)).encode())
        prov = Mock()
        prov.name = "aws"
        prov.template_env_var = "CODER_AWS_TEMPLATE"
        prov.read_userdata.return_value = userdata
        machine = inst(state="running", provider="aws")
        with tempfile.TemporaryDirectory() as directory:
            tpl = Path(directory)
            for filename, _ in LinuxGuest.helpers:
                (tpl / filename).write_text(f"# {filename}\n")
            with patch.dict(controller.os.environ, {"CODER_AWS_TEMPLATE": directory}), \
                    patch.object(LinuxGuest, "remote", autospec=True) as remote_mock:
                controller.repair_bootstrap(prov, machine)
                controller.install_worker_helpers(prov, machine)
        self.assertEqual(remote_mock.call_count, 2)
        repair_script = remote_mock.call_args_list[0].args[1][3]
        repair_payload = json.loads(remote_mock.call_args_list[0].kwargs["input"])
        self.assertIn("90-coder-workspace.conf", repair_script)
        self.assertIn("coder-job-", repair_payload["needrestart_conf"])
        install_script = remote_mock.call_args_list[1].args[1][3]
        install_payload = json.loads(remote_mock.call_args_list[1].kwargs["input"])
        self.assertIn("90-coder-workspace.conf", install_script)
        self.assertIn("coder-job-", install_payload["needrestart_conf"])

    def test_gc_clears_or_resets_stale_stopped_since_on_running_instances(self):
        now = dt.datetime.now(dt.timezone.utc)
        old_stop = (now - dt.timedelta(hours=30)).isoformat()
        live_with_stale = inst(
            id="i-live", name="resumed-ws", state="running",
            tags={"LeaseExpiresAt": (now + dt.timedelta(minutes=15)).isoformat(), "StoppedSince": old_stop},
        )
        expired_with_stale = inst(
            id="i-exp", name="expired-ws", state="running",
            tags={"LeaseExpiresAt": "2020-01-01T00:00:00+00:00", "StoppedSince": old_stop},
        )
        prov = Mock()
        prov.name = "aws"
        prov.template_name = "aws-private"
        prov.list_instances.return_value = [live_with_stale, expired_with_stale]
        prov.get_instance.side_effect = lambda iid: live_with_stale if iid == "i-live" else expired_with_stale
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(controller, "STATE", Path(directory)), \
                patch.object(controller, "api", side_effect=[{"id": "owner-1"}, {"workspaces": []}]), \
                patch.object(controller.subprocess, "run"):
            result = controller.gc_workspaces([prov], self.settings)
        self.assertEqual(result["stopped"], ["aws:expired-ws"])
        prov.stop_instance.assert_called_once_with(expired_with_stale)
        tag_calls = {c.args[0].id: c.args[1] for c in prov.set_tags.call_args_list}
        self.assertEqual(tag_calls["i-live"], {"StoppedSince": ""})
        reset_since = dt.datetime.fromisoformat(tag_calls["i-exp"]["StoppedSince"])
        self.assertLess(abs((reset_since - now).total_seconds()), 10)


if __name__ == "__main__":
    unittest.main()
