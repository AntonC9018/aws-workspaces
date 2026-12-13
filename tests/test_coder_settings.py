import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location("settings", Path(__file__).resolve().parents[1] / "scripts/coder_workspace/settings.py")
settings = importlib.util.module_from_spec(spec)
spec.loader.exec_module(settings)


class SettingsTests(unittest.TestCase):
    def test_defaults_require_no_personal_configuration(self):
        with tempfile.TemporaryDirectory() as directory:
            value = settings.load(Path(directory) / "missing.json")
        self.assertEqual(value["managed_by"], "coder-workspaces")
        self.assertEqual(value["coder_url"], "http://127.0.0.1:7080")
        self.assertEqual(value["github_owner"], "")
        self.assertEqual(value["delete_after_stopped_hours"], "24")
        self.assertEqual(value["oci_region"], "eu-turin-1")
        self.assertEqual(value["oci_enabled"], "false")
        self.assertEqual(value["gcp_project"], "")
        self.assertEqual(value["gcp_zone"], "europe-west1-b")

    def test_existing_deployment_names_and_urls_can_be_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            values = {"managed_by": "existing-manager", "guard_name": "existing-guard",
                      "iam_user": "existing-controller", "coder_url": "https://coder.example.com/"}
            path.write_text(json.dumps(values))
            loaded = settings.load(path)
        self.assertEqual(loaded["managed_by"], values["managed_by"])
        self.assertEqual(loaded["coder_url"], "https://coder.example.com")

    def test_long_browser_session_is_configurable(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps({"session_duration": "876000h"}))
            self.assertEqual(settings.load(path)["session_duration"], "876000h")

    def test_invalid_configuration_fails_before_cloud_operations(self):
        bad_values = (
            {"session_duration": "0h"},
            {"session_duration": "876001h"},
            {"region": "us-east-1"},
            {"oci_region": "eu-frankfurt-1"},
            {"managed_by": "../bad"},
            {"coder_url": "https://user:secret@example.com"},
            {"delete_after_stopped_hours": "999"},
            {"oci_trial_expires": "not-a-date"},
            {"oci_trial_spend_limit_usd": "-5"},
            {"oci_subnet_id": "not-an-ocid"},
            {"oci_enabled": "yes"},
            {"gcp_project": "Bad_Project"},
            {"gcp_zone": "us-central1-a"},
            {"gcp_image": "ubuntu-2404"},
            {"gcp_budget_usd": "0"},
            {"gcp_spend_cap_usd": "-1"},
            {"gcp_max_run_hours": "0"},
            {"gcp_max_run_hours": "500"},
            {"unknown": "value"},
        )
        for value in bad_values:
            with self.subTest(value=value), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "config.json"
                path.write_text(json.dumps(value))
                with self.assertRaises(ValueError):
                    settings.load(path)
