import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: E402,F401  tests use router/config.example.py and tests/clusters.test.json
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import preflight  # noqa: E402
from preflight import configuration_gaps, literal_settings


class PreflightTests(unittest.TestCase):
    def test_config_is_parsed_without_executing_python(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.py"
            sentinel = Path(tmp) / "must-not-exist"
            path.write_text("from pathlib import Path\nPath(" + repr(str(sentinel)) + ").touch()\n"
                            "APP_ID = 'cli_example'\n")
            self.assertEqual(literal_settings(path)["APP_ID"], "cli_example")
            self.assertFalse(sentinel.exists())

    def test_open_id_placeholder_keeps_configuration_incomplete(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.py"
            path.write_text("APP_ID='cli_testapp0001'\nUSER_OPEN_ID='ou_xxxxxxxxx'\n"
                            "LARK_PROFILE='macbot'\nLARK_CONFIG_DIR='/test/macbot'\n")
            self.assertEqual(configuration_gaps(path), ["USER_OPEN_ID"])


    def test_template_values_count_as_not_filled_in(self):
        path = Path(__file__).resolve().parents[1] / "router" / "config.example.py"
        gaps = configuration_gaps(path)
        self.assertIn("APP_ID", gaps)
        self.assertIn("USER_OPEN_ID", gaps)
        self.assertNotIn("LARK_CONFIG_DIR", gaps)  # str(Path.home() / ...) is read without running the file

    def test_home_path_expression_is_worked_out_and_nothing_else(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.py"
            path.write_text("from pathlib import Path\nA = str(Path.home() / '.config' / 'x')\nB = Path.home() / 'y'\n"
                            "C = str(Path.cwd() / 'z')\nD = open('/etc/passwd').read()\n")
            values = literal_settings(path)
            self.assertEqual(values["A"], str(Path.home() / ".config" / "x"))
            self.assertEqual(values["B"], str(Path.home() / "y"))
            self.assertNotIn("C", values)
            self.assertNotIn("D", values)

    def test_missing_reference_files_are_skipped_not_fatal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "router").mkdir()
            (root / "router" / "config.py").write_text("APP_ID='cli_testapp0001'\n")
            res = preflight.check(root)
            row = [c for c in res["checks"] if c["check"] == "upstream_files_unchanged"][0]
            self.assertTrue(row["ok"])
            self.assertIn("skipped", row)


    def test_fresh_clone_without_config_is_reported_not_a_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(configuration_gaps(Path(tmp) / "router" / "config.py"), [preflight.MISSING_CONFIG])

    def test_a_linux_only_machine_is_not_asked_for_the_macs_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(preflight.check(Path(tmp), platform="linux")["missing_bridge_fields"], [])
            self.assertEqual(preflight.check(Path(tmp), platform="mac")["missing_bridge_fields"],
                             [preflight.MISSING_CONFIG])


if __name__ == "__main__":
    unittest.main()
