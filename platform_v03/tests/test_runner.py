import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "m1_runner", Path(__file__).resolve().parents[1] / "scripts" / "m1.py")
m1 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m1)


class RunnerSafetyTest(unittest.TestCase):
    def test_cleanup_refuses_account_mismatch(self):
        with patch.object(m1, "identity", return_value="222222222222"), \
                patch.object(m1, "tf") as tf:
            with self.assertRaisesRegex(RuntimeError, "account changed"):
                m1.cleanup(Path("/tmp/mock"), {"region": "us-east-1", "name": "adp-m1-test",
                                              "account_id": "111111111111"})
            tf.assert_not_called()

    def test_access_denied_is_not_absence(self):
        error = subprocess.CompletedProcess([], 254, "", "An error occurred (403) when calling HeadBucket")
        with patch.object(m1, "aws", return_value=error):
            self.assertFalse(m1.confirmed_absent("us-east-1", ["s3api", "head-bucket"], ["404"]))

    def test_expected_absence(self):
        error = subprocess.CompletedProcess([], 254, "", "An error occurred (404) when calling HeadBucket")
        with patch.object(m1, "aws", return_value=error):
            self.assertTrue(m1.confirmed_absent("us-east-1", ["s3api", "head-bucket"], ["404"]))

    def test_no_apply_without_confirmation(self):
        with tempfile.TemporaryDirectory() as path, \
                patch.object(m1, "RUNS", Path(path)), \
                patch.object(m1, "preflight", return_value="111111111111"), \
                patch.object(m1, "tf") as tf, \
                patch("builtins.input", return_value="NO"), \
                patch.object(m1, "verify") as verify, \
                patch.object(m1, "cleanup") as cleanup:
            m1.run("us-east-1", False)
            self.assertEqual([c.args[1] for c in tf.call_args_list], ["init", "validate", "plan"])
            verify.assert_not_called()
            cleanup.assert_not_called()

    def test_failed_apply_attempts_cleanup(self):
        def terraform(_directory, action, *args):
            if action == "apply":
                raise RuntimeError("mock failed apply")

        with tempfile.TemporaryDirectory() as path, \
                patch.object(m1, "RUNS", Path(path)), \
                patch.object(m1, "preflight", return_value="111111111111"), \
                patch.object(m1, "identity", return_value="111111111111"), \
                patch.object(m1, "tf", side_effect=terraform), \
                patch("builtins.input", return_value="APPLY"), \
                patch.object(m1, "verify") as verify, \
                patch.object(m1, "cleanup") as cleanup:
            with self.assertRaisesRegex(RuntimeError, "mock failed apply"):
                m1.run("us-east-1", False)
            verify.assert_not_called()
            cleanup.assert_called_once()


if __name__ == "__main__":
    unittest.main()
