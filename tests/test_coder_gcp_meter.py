import datetime as dt
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from coder_workspace import controller
from coder_workspace.providers import GcpProvider
from coder_workspace.providers.gcp_meter import (
    EXTERNAL_IPV4_HOURLY, HOURS_PER_MONTH, IMAGE_STORAGE_GB_MONTH, MACHINE_HOURLY, PD_BALANCED_GB_MONTH,
    SpendLedger, billed_hours, month_window,
)
from coder_workspace.settings import load as load_settings
from test_coder_gcp import FakeGcloud

NOW = dt.datetime(2026, 12, 13, 12, 0, tzinfo=dt.timezone.utc)
RUN_RATE = MACHINE_HOURLY["e2-small"] + EXTERNAL_IPV4_HOURLY
DISK_RATE = 30 * PD_BALANCED_GB_MONTH / HOURS_PER_MONTH


def at(hours_ago: float) -> str:
    return (NOW - dt.timedelta(hours=hours_ago)).isoformat()


def instance(name="coder-ws-1", status="RUNNING", size="e2-small", created=10.0, start=None, stop=None, disk_gb=30):
    raw = {"name": name, "status": status, "creationTimestamp": at(created),
           "labels": {"managed_by": "coder-workspaces", "instance_size": size},
           "metadata": {"items": [{"key": "WorkspaceName", "value": name.removeprefix("coder-")}]},
           "disks": [{"diskSizeGb": str(disk_gb)}]}
    if start is not None:
        raw["lastStartTimestamp"] = at(start)
    if stop is not None:
        raw["lastStopTimestamp"] = at(stop)
    return raw


class MeterTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.ledger = SpendLedger(Path(self.directory.name) / "gcp-spend.json")

    def tearDown(self):
        self.directory.cleanup()

    def test_partial_hours_round_up_and_stay_inside_the_month(self):
        window = month_window(NOW)
        self.assertEqual(billed_hours(NOW - dt.timedelta(minutes=61), None, window, NOW), 2)
        self.assertEqual(billed_hours(NOW - dt.timedelta(days=40), None, window, NOW), 12 * 24 + 12)
        self.assertEqual(billed_hours(None, None, window, NOW), 0)

    def test_runs_close_at_the_observed_stop_and_disks_bill_while_stopped(self):
        self.ledger.observe([instance(start=2.5)], [], NOW - dt.timedelta(hours=1))
        self.ledger.observe([instance(status="TERMINATED", start=2.5, stop=2.0)], [], NOW)
        [record] = self.ledger.data["instances"].values()
        self.assertEqual(record["runs"], [[at(2.5), at(2.0)]])
        self.assertAlmostEqual(self.ledger.month_to_date(NOW), RUN_RATE * 1 + DISK_RATE * 10)

    def test_restarts_unseen_by_the_laptop_are_still_charged(self):
        self.ledger.observe([instance(start=9.0)], [], NOW - dt.timedelta(hours=8))
        # The laptop missed the stop; the next listing already shows a later start.
        self.ledger.observe([instance(start=3.0)], [], NOW)
        runs = self.ledger.data["instances"]["coder-ws-1"]["runs"]
        self.assertEqual(runs, [[at(9.0), at(3.0)], [at(3.0), None]])
        self.assertAlmostEqual(self.ledger.month_to_date(NOW), RUN_RATE * 9 + DISK_RATE * 10)

    def test_vanished_instances_and_images_are_charged_until_observed_gone(self):
        image = {"name": "coder-img", "creationTimestamp": at(5.0), "diskSizeGb": "40"}
        self.ledger.observe([instance(start=4.0)], [image], NOW - dt.timedelta(hours=2))
        self.ledger.observe([], [], NOW)
        record = self.ledger.data["instances"]["coder-ws-1"]
        self.assertEqual(record["deleted"], NOW.isoformat())
        self.assertEqual(record["runs"], [[at(4.0), NOW.isoformat()]])
        costs = self.ledger.breakdown(NOW + dt.timedelta(hours=5))
        self.assertAlmostEqual(costs["ws-1"], RUN_RATE * 4 + DISK_RATE * 10)
        self.assertAlmostEqual(costs["image coder-img"], 40 * 5 * IMAGE_STORAGE_GB_MONTH / HOURS_PER_MONTH)

    def test_unknown_sizes_are_charged_at_the_largest_size(self):
        self.ledger.observe([instance(size="n2-standard-64", start=1.0, disk_gb=0)], [], NOW)
        self.assertAlmostEqual(self.ledger.month_to_date(NOW), max(MACHINE_HOURLY.values()) + EXTERNAL_IPV4_HOURLY)

    def test_storage_deleted_before_last_month_is_pruned(self):
        old = NOW - dt.timedelta(days=60)
        self.ledger.observe([instance(start=1.0)], [], old)
        self.ledger.observe([], [], old)
        self.ledger.observe([], [], NOW)
        self.assertEqual(self.ledger.data["instances"], {})


class SpendCapTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.state = Path(self.directory.name)
        (self.state / "gcp-infra.json").write_text(json.dumps({"network": "n", "subnetwork": "s", "budget": "b"}))
        self.settings = load_settings(Path("/nonexistent/coder-test/config.json")) | {"gcp_project": "demo-project"}

    def tearDown(self):
        self.directory.cleanup()

    def provider(self, instances, cap="8"):
        fake = FakeGcloud({("compute", "instances", "list"): instances, ("compute", "images", "list"): []})
        prov = GcpProvider(self.settings | {"gcp_spend_cap_usd": cap}, state_dir=self.state, runner=fake)
        prov._clock = lambda: NOW
        return prov, fake

    def test_create_is_refused_when_projection_exceeds_the_cap(self):
        prov, _ = self.provider([instance(size="e2-standard-8", start=10.0)], cap="4")
        spent = 10 * (MACHINE_HOURLY["e2-standard-8"] + EXTERNAL_IPV4_HOURLY) + DISK_RATE * 10
        prov.assert_guard(instance_type="e2-small", check_create=True, disk_gb=30)
        with self.assertRaisesRegex(RuntimeError, f"\\${spent:.2f} \\+ projected"):
            prov.assert_guard(instance_type="e2-standard-8", lease_seconds=4 * 3600)

    def test_reaching_the_cap_blocks_every_renewal(self):
        prov, _ = self.provider([instance(size="e2-standard-8", start=30.0, created=30.0)], cap="5")
        with self.assertRaisesRegex(RuntimeError, "spend cap reached"):
            prov.assert_guard(instance_type="e2-small")

    def test_unplanned_checks_reuse_a_fresh_ledger(self):
        prov, fake = self.provider([instance(start=1.0)])
        prov.assert_guard(instance_type="e2-small")
        prov.assert_guard(instance_type="e2-small")
        self.assertEqual(len(fake.called("compute", "instances", "list")), 1)
        prov.assert_guard(instance_type="e2-small", lease_seconds=300)
        self.assertEqual(len(fake.called("compute", "instances", "list")), 2)

    def test_reconcile_stops_running_workers_at_the_cap_and_reports_usage(self):
        prov, fake = self.provider([instance(size="e2-standard-8", start=30.0, created=30.0)], cap="5")
        prov.enforce_spend_cap()
        self.assertEqual(len(fake.called("compute", "instances", "stop")), 1)
        report = prov.usage_report()
        self.assertIn("ws-1", report)
        self.assertIn("gcp_spend_cap_usd", report)

    def test_under_the_cap_nothing_is_stopped(self):
        prov, fake = self.provider([instance(start=1.0)])
        prov.enforce_spend_cap()
        self.assertEqual(fake.called("compute", "instances", "stop"), [])


class ControllerSpendTests(unittest.TestCase):
    def test_new_work_is_priced_but_lease_release_is_not(self):
        guard = Mock()
        prov = Mock(assert_guard=guard)
        machine = Mock(id="i-1", tags={"InstanceSize": "e2-small"})
        prov.get_instance.return_value = Mock(lease_expires_at=None)
        controller.renew(prov, machine, 1200)
        guard.assert_called_with(instance_type="e2-small", lease_seconds=1200)
        with patch.object(controller, "guest_lease", return_value=None):
            controller.release_lease(prov, machine, owner="job:x")
        guard.assert_called_with(instance_type="e2-small", lease_seconds=None)

    def test_reconcile_enforces_spend_caps(self):
        prov = Mock(template_name="gcp-private")
        prov.name = "gcp"
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(controller, "STATE", Path(directory)), \
                patch.object(controller, "api", side_effect=[{"workspaces": []}, {"id": "owner-1"}]), \
                patch.object(controller, "gc_workspaces"):
            controller.reconcile(load_settings(Path("/nonexistent/x.json")), providers=[prov])
        prov.enforce_spend_cap.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
