import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("lease", ROOT / "assets/coder/workspace_lease.py")
lease = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lease)


class LeaseTests(unittest.TestCase):
    def test_default_is_five_minutes_and_expiry_stops(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "lease.json"
            with patch.object(lease, "STATE", state), \
                    patch.object(lease, "current_boot_id", return_value="boot-1"), \
                    patch.object(lease.time, "time", return_value=1000):
                with patch("sys.argv", ["workspace-lease", "hold"]):
                    lease.main()
                data = json.loads(state.read_text())
                self.assertEqual(data["until"], 1300)
                # Ownerless hold maps to 'legacy' so unpatched boot scripts never masquerade as user holds.
                self.assertEqual(list(data["leases"].keys()), ["legacy"])
            with patch.object(lease, "STATE", state), \
                    patch.object(lease, "current_boot_id", return_value="boot-1"), \
                    patch.object(lease.subprocess, "run") as run:
                with patch("sys.argv", ["workspace-lease", "tick"]):
                    with patch.object(lease.time, "time", return_value=1299):
                        lease.main()
                        run.assert_not_called()
                    with patch.object(lease.time, "time", return_value=1300):
                        lease.main()
                        run.assert_called_once_with(["systemctl", "poweroff"], check=True)
                    # A second tick after expiry never re-grants boot grace on the same boot.
                    with patch.object(lease.time, "time", return_value=1315):
                        lease.main()
                        self.assertEqual(run.call_count, 2)

    def test_new_boot_id_discards_pre_stop_holds_and_expired_timestamps(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "lease.json"
            # Case 1: long hold existed before stop; resume on a new boot must not keep it.
            with patch.object(lease, "STATE", state), \
                    patch.object(lease, "current_boot_id", return_value="boot-old"), \
                    patch.object(lease.time, "time", return_value=1000), \
                    patch("sys.argv", ["workspace-lease", "hold", "7200", "--owner", "hold"]):
                lease.main()
            with patch.object(lease, "STATE", state), \
                    patch.object(lease, "current_boot_id", return_value="boot-new"), \
                    patch.object(lease.time, "time", return_value=2000), \
                    patch.object(lease.subprocess, "run") as run:
                with patch("sys.argv", ["workspace-lease", "tick"]):
                    lease.main()
                run.assert_not_called()
                data = json.loads(state.read_text())
                self.assertEqual(data["until"], 2600)
                self.assertEqual(data["boot_id"], "boot-new")
                self.assertNotIn("hold", data["leases"])
            # Case 2: expired state from previous boot must grant boot grace on resume, not poweroff at 30s.
            state.write_text(json.dumps({"until": 1300, "idle_until": 1300, "leases": {}, "boot_id": "boot-expired"}))
            with patch.object(lease, "STATE", state), \
                    patch.object(lease, "current_boot_id", return_value="boot-resumed"), \
                    patch.object(lease.time, "time", return_value=5000), \
                    patch.object(lease.subprocess, "run") as run, \
                    patch("sys.argv", ["workspace-lease", "tick"]):
                lease.main()
                run.assert_not_called()
            self.assertEqual(json.loads(state.read_text())["until"], 5600)

    def test_uninitialized_tick_grants_boot_grace_that_release_boot_drops_to_five_minutes(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "lease.json"
            with patch.object(lease, "STATE", state), \
                    patch.object(lease, "current_boot_id", return_value="boot-1"), \
                    patch.object(lease.subprocess, "run") as run:
                with patch.object(lease.time, "time", return_value=1000), \
                        patch("sys.argv", ["workspace-lease", "tick"]):
                    lease.main()
                run.assert_not_called()
                self.assertEqual(json.loads(state.read_text())["until"], 1600)
                buf = io.StringIO()
                with patch.object(lease.time, "time", return_value=1060), \
                        patch("sys.argv", ["workspace-lease", "release", "--owner", "boot", "--json"]), \
                        patch("sys.stdout", buf):
                    lease.main()
                payload = json.loads(buf.getvalue())
                self.assertEqual(payload["until"], 1360)
                self.assertEqual(payload["remaining"], 300.0)

    def test_named_release_preserves_other_job_even_before_systemd_starts_it(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "lease.json"
            with patch.object(lease, "STATE", state), \
                    patch.object(lease, "current_boot_id", return_value="boot-1"), \
                    patch.object(lease.time, "time", return_value=1000):
                with patch("sys.argv", ["workspace-lease", "hold", "2700", "--owner", "job:coder-job-a"]):
                    lease.main()
                with patch("sys.argv", ["workspace-lease", "hold", "3600", "--owner", "job:coder-job-b"]):
                    lease.main()
                with patch.object(lease, "other_job_running", return_value=False), \
                        patch("sys.argv", ["workspace-lease", "release", "--owner", "job:coder-job-a"]):
                    lease.main()
                data = json.loads(state.read_text())
                self.assertEqual(data["until"], 4600)
                self.assertEqual(list(data["leases"].keys()), ["job:coder-job-b"])

    def test_releasing_job_sync_or_boot_never_shortens_explicit_hold(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "lease.json"
            with patch.object(lease, "STATE", state), \
                    patch.object(lease, "current_boot_id", return_value="boot-1"), \
                    patch.object(lease.time, "time", return_value=1000):
                with patch("sys.argv", ["workspace-lease", "hold", "3600", "--owner", "hold"]):
                    lease.main()
                with patch("sys.argv", ["workspace-lease", "hold", "600", "--owner", "boot"]):
                    lease.main()
                with patch("sys.argv", ["workspace-lease", "hold", "900", "--owner", "op:sync-1"]):
                    lease.main()
                with patch("sys.argv", ["workspace-lease", "hold", "600", "--owner", "job:coder-job-1"]):
                    lease.main()
                for owner in ("boot", "op:sync-1", "job:coder-job-1"):
                    with patch.object(lease, "other_job_running", return_value=False), \
                            patch("sys.argv", ["workspace-lease", "release", "--owner", owner]):
                        lease.main()
                    self.assertEqual(json.loads(state.read_text())["until"], 4600)

    def test_legacy_interoperability_and_upgrade_releases(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "lease.json"
            # 1. Higher scalar 'until' written by an older helper is preserved.
            state.write_text(json.dumps({"until": 4600, "idle_until": 1400, "leases": {}, "boot_id": "boot-1"}))
            with patch.object(lease, "STATE", state), \
                    patch.object(lease, "current_boot_id", return_value="boot-1"), \
                    patch.object(lease.time, "time", return_value=2000), \
                    patch.object(lease.subprocess, "run") as run, \
                    patch("sys.argv", ["workspace-lease", "tick"]):
                lease.main()
                run.assert_not_called()
            self.assertEqual(json.loads(state.read_text())["until"], 4600)
            # 2. Releasing a job also clears migrated 'legacy' when no other job is running.
            with patch.object(lease, "STATE", state), \
                    patch.object(lease, "current_boot_id", return_value="boot-1"), \
                    patch.object(lease.time, "time", return_value=2000), \
                    patch.object(lease, "other_job_running", return_value=False), \
                    patch("sys.argv", ["workspace-lease", "release", "--owner", "job:coder-job-old"]):
                lease.main()
            self.assertEqual(json.loads(state.read_text())["until"], 2300)
            # 3. Releasing boot clears a pre-upgrade 600s boot legacy lease, but keeps a multi-hour legacy hold.
            state.write_text(json.dumps({"until": 2550}))
            with patch.object(lease, "STATE", state), \
                    patch.object(lease, "current_boot_id", return_value="boot-1"), \
                    patch.object(lease.time, "time", return_value=2000), \
                    patch("sys.argv", ["workspace-lease", "release", "--owner", "boot"]):
                lease.main()
            self.assertEqual(json.loads(state.read_text())["until"], 2300)
            state.write_text(json.dumps({"until": 9000}))
            with patch.object(lease, "STATE", state), \
                    patch.object(lease, "current_boot_id", return_value="boot-1"), \
                    patch.object(lease.time, "time", return_value=2000), \
                    patch("sys.argv", ["workspace-lease", "release", "--owner", "boot"]):
                lease.main()
            self.assertEqual(json.loads(state.read_text())["until"], 9000)

    def test_completion_returns_long_job_to_five_minute_idle(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "lease.json"
            state.write_text(json.dumps({"until": 10000}))
            with patch.object(lease, "STATE", state), patch.object(lease.time, "time", return_value=1000), \
                    patch.object(lease, "other_job_running", return_value=False):
                with patch("sys.argv", ["workspace-lease", "complete"]):
                    lease.main()
                self.assertEqual(json.loads(state.read_text())["until"], 1300)

    def test_completion_keeps_hold_of_a_job_that_already_started(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "lease.json"
            state.write_text(json.dumps({"until": 10000}))
            with patch.object(lease, "STATE", state), patch.object(lease.time, "time", return_value=1000), \
                    patch.object(lease, "other_job_running", return_value=True):
                with patch("sys.argv", ["workspace-lease", "complete"]):
                    lease.main()
                self.assertEqual(json.loads(state.read_text())["until"], 10000)

    def test_legacy_complete_preserves_explicit_hold_and_fails_closed_on_systemctl_error(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "lease.json"
            with patch.object(lease, "STATE", state), \
                    patch.object(lease, "current_boot_id", return_value="boot-1"), \
                    patch.object(lease.time, "time", return_value=1000):
                with patch("sys.argv", ["workspace-lease", "hold", "3600", "--owner", "hold"]):
                    lease.main()
                with patch("sys.argv", ["workspace-lease", "hold", "1800", "--owner", "job:coder-job-1"]):
                    lease.main()
                with patch.object(lease, "other_job_running", return_value=False), \
                        patch("sys.argv", ["workspace-lease", "complete"]):
                    lease.main()
                data = json.loads(state.read_text())
                self.assertEqual(data["until"], 4600)
                self.assertNotIn("job:coder-job-1", data["leases"])
                self.assertIn("hold", data["leases"])
        with patch.object(lease.subprocess, "run", return_value=Mock(returncode=1, stdout="")):
            self.assertTrue(lease.other_job_running())

    def test_status_complete_owner_and_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "lease.json"
            buf = io.StringIO()
            with patch.object(lease, "STATE", state), \
                    patch.object(lease, "current_boot_id", return_value="boot-1"), \
                    patch.object(lease.time, "time", return_value=1000):
                with patch("sys.argv", ["workspace-lease", "hold", "900", "--owner", "op:test"]), \
                        patch("sys.stdout", buf):
                    lease.main()
                with patch("sys.argv", ["workspace-lease", "status"]), patch("sys.stdout", buf):
                    lease.main()
                status_payload = json.loads(buf.getvalue())
                self.assertEqual(status_payload["remaining"], 900.0)
                with patch("sys.argv", ["workspace-lease", "complete", "--owner", "op:test"]):
                    lease.main()
                self.assertEqual(json.loads(state.read_text())["until"], 1300)
                with patch("sys.argv", ["workspace-lease", "release"]), self.assertRaises(SystemExit):
                    lease.main()
                with patch("sys.argv", ["workspace-lease", "hold", "300", "--owner", "bad/owner"]), \
                        self.assertRaises(SystemExit):
                    lease.main()

    def test_workspace_job_finalize_writes_atomically_and_releases_owned_lease(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            fake_bin = home / "bin"
            fake_bin.mkdir()
            recorded = home / "sudo-call.json"
            sudo_stub = fake_bin / "sudo"
            sudo_stub.write_text(
                f"#!{sys.executable}\nimport json, sys\n"
                f"open({str(recorded)!r}, 'w').write(json.dumps(sys.argv[1:]))\n"
            )
            sudo_stub.chmod(0o755)
            env = {
                "HOME": str(home),
                "PATH": f"{fake_bin}:/usr/bin:/bin",
                "SERVICE_RESULT": "success",
                "EXIT_CODE": "exited",
                "EXIT_STATUS": "0",
            }
            subprocess.run(
                [sys.executable, str(ROOT / "assets/coder/workspace_job.py"), "finalize", "coder-job-abc123"],
                env=env, check=True,
            )
            record = json.loads((home / ".local/state/coder-jobs/coder-job-abc123/result.json").read_text())
            self.assertEqual(record["service_result"], "success")
            self.assertFalse((home / ".local/state/coder-jobs/coder-job-abc123/result.json.tmp").exists())
            self.assertEqual(
                json.loads(recorded.read_text()),
                ["/usr/local/bin/workspace-lease", "release", "--owner", "job:coder-job-abc123"],
            )

    def test_workspace_job_run_restores_bounded_lease_after_restart_without_extending_deadline(self):
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            home = tmp / "home"
            home.mkdir()
            state_file = tmp / "lease.json"
            fake_bin = tmp / "bin"
            fake_bin.mkdir()
            job_id = "coder-job-restart1"
            t_start = 1_700_000_000.0
            timeout_sec = 7000
            t_restart = t_start + 60.0

            lease_shim = fake_bin / "workspace-lease-shim"
            lease_shim.write_text(
                f"#!{sys.executable}\n"
                "import importlib.util, os, sys\n"
                "from pathlib import Path\n"
                "from unittest.mock import patch\n"
                f"spec = importlib.util.spec_from_file_location('wl', {str(ROOT / 'assets/coder/workspace_lease.py')!r})\n"
                "wl = importlib.util.module_from_spec(spec)\n"
                "spec.loader.exec_module(wl)\n"
                "now = float(os.environ['FAKE_NOW'])\n"
                f"with patch.object(wl, 'STATE', Path({str(state_file)!r})), \\\n"
                "     patch.object(wl, 'current_boot_id', return_value='boot-1'), \\\n"
                "     patch.object(wl, 'other_job_running', return_value=True), \\\n"
                "     patch.object(wl.time, 'time', return_value=now):\n"
                "    sys.argv = ['workspace-lease', *sys.argv[1:]]\n"
                "    wl.main()\n"
            )
            lease_shim.chmod(0o755)
            sudo_stub = fake_bin / "sudo"
            sudo_stub.write_text(
                f"#!{sys.executable}\n"
                "import subprocess, sys\n"
                "args = sys.argv[1:]\n"
                "if args and args[0] == '/usr/local/bin/workspace-lease':\n"
                f"    sys.exit(subprocess.run([{str(lease_shim)!r}, *args[1:]]).returncode)\n"
                "sys.exit(subprocess.run(args).returncode)\n"
            )
            sudo_stub.chmod(0o755)

            # 1. Controller acquires initial 7300s job lease and initial run writes deadline.
            with patch.object(lease, "STATE", state_file), \
                    patch.object(lease, "current_boot_id", return_value="boot-1"), \
                    patch.object(lease.time, "time", return_value=t_start), \
                    patch("sys.argv", ["workspace-lease", "hold", str(timeout_sec + 300), "--owner", f"job:{job_id}"]):
                lease.main()
            job_dir = home / ".local/state/coder-jobs" / job_id
            job_dir.mkdir(parents=True)
            (job_dir / "deadline").write_text(str(t_start + timeout_sec))

            # 2. Simulate external systemctl restart: ExecStopPost finalize releases the job lease,
            #    then ExecStart re-runs workspace-job run.
            env = {
                "HOME": str(home),
                "PATH": f"{fake_bin}:/usr/bin:/bin",
                "FAKE_NOW": str(t_restart),
                "SERVICE_RESULT": "signal",
                "EXIT_CODE": "killed",
                "EXIT_STATUS": "TERM",
            }
            subprocess.run(
                [sys.executable, str(ROOT / "assets/coder/workspace_job.py"), "finalize", job_id],
                env=env, check=True,
            )
            # Run workspace-job with a fake clock at t_restart via a tiny launcher so deadline math is deterministic.
            runner = (
                "import runpy, sys, time; "
                f"time.time = lambda: {t_restart!r}; "
                "sys.argv = sys.argv[1:]; "
                "runpy.run_path(sys.argv[0], run_name='__main__')"
            )
            child = (
                f"import json, pathlib; "
                f"pathlib.Path({str(tmp / 'lease-mid.json')!r}).write_text(pathlib.Path({str(state_file)!r}).read_text())"
            )
            subprocess.run(
                [sys.executable, "-c", runner, str(ROOT / "assets/coder/workspace_job.py"),
                 "run", job_id, str(timeout_sec), sys.executable, "-c", child],
                env=env, check=True,
            )

            mid_state = json.loads((tmp / "lease-mid.json").read_text())
            self.assertIn(f"job:{job_id}", mid_state["leases"])
            # Preserves original deadline (t_start + 7000 + 300) without extending to t_restart + 7300.
            self.assertEqual(mid_state["leases"][f"job:{job_id}"], t_start + timeout_sec + 300)
            self.assertEqual(float((job_dir / "deadline").read_text()), t_start + timeout_sec)
            # Tick 5m05s after restart must NOT power off while restored job lease is active.
            with patch.object(lease, "STATE", state_file), \
                    patch.object(lease, "current_boot_id", return_value="boot-1"), \
                    patch.object(lease.time, "time", return_value=t_restart + 305), \
                    patch.object(lease.subprocess, "run") as run_mock, \
                    patch("sys.argv", ["workspace-lease", "tick"]):
                lease.main()
            run_mock.assert_not_called()

    def test_workspace_job_run_exits_124_without_spawning_or_holding_when_deadline_expired(self):
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            home = tmp / "home"
            home.mkdir()
            fake_bin = tmp / "bin"
            fake_bin.mkdir()
            sudo_marker = tmp / "sudo-called"
            sudo_stub = fake_bin / "sudo"
            sudo_stub.write_text(f"#!{sys.executable}\nimport pathlib; pathlib.Path({str(sudo_marker)!r}).write_text('1')\n")
            sudo_stub.chmod(0o755)
            job_id = "coder-job-expired1"
            job_dir = home / ".local/state/coder-jobs" / job_id
            job_dir.mkdir(parents=True)
            (job_dir / "deadline").write_text("1000.0")
            child_marker = tmp / "child-ran"
            runner = (
                "import runpy, sys, time; "
                "time.time = lambda: 1050.0; "
                "sys.argv = sys.argv[1:]; "
                "runpy.run_path(sys.argv[0], run_name='__main__')"
            )
            res = subprocess.run(
                [sys.executable, "-c", runner, str(ROOT / "assets/coder/workspace_job.py"),
                 "run", job_id, "300", sys.executable, "-c", f"import pathlib; pathlib.Path({str(child_marker)!r}).write_text('1')"],
                env={"HOME": str(home), "PATH": f"{fake_bin}:/usr/bin:/bin"},
            )
            self.assertEqual(res.returncode, 124)
            self.assertFalse(child_marker.exists())
            self.assertFalse(sudo_marker.exists())
            record = json.loads((job_dir / "result.json").read_text())
            self.assertTrue(record["timed_out"])
            self.assertEqual(record["exit_status"], 124)


if __name__ == "__main__":
    unittest.main()
