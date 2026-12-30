import sys
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import m2


class M2RunnerTest(unittest.TestCase):
    def test_preflight_refuses_unavailable_region(self):
        with patch.object(m2.m1,"preflight",return_value="111111111111"), \
             patch.object(m2.m1,"aws_json",return_value={"regionAvailability":"NOT_AVAILABLE"}):
            with self.assertRaisesRegex(RuntimeError,"not available"):
                m2.preflight("us-east-1")

    def test_cleanup_account_guard_before_any_action(self):
        with patch.object(m2.m1,"identity",return_value="222222222222"), \
             patch.object(m2,"stop_workflow") as stop:
            with self.assertRaisesRegex(RuntimeError,"account changed"):
                m2.cleanup(Path("/tmp"),m2.make_config("us-east-1","111111111111","a"*16))
            stop.assert_not_called()

    def test_no_deployment_without_confirmation(self):
        with TemporaryDirectory() as directory, \
             patch.object(m2,"RUNS",Path(directory)), \
             patch.object(m2,"preflight",return_value="111111111111"), \
             patch.object(m2.m1,"tf") as tf, \
             patch("builtins.input",return_value="NO"), \
             patch.object(m2,"verify") as verify, \
             patch.object(m2,"cleanup") as cleanup:
            m2.run("us-east-1",False)
            self.assertEqual([c.args[1] for c in tf.call_args_list],["init","validate","plan"])
            verify.assert_not_called()
            cleanup.assert_not_called()

    def test_text_only_persists_explicit_ocr_disabled_flag(self):
        with TemporaryDirectory() as directory, \
             patch.object(m2,"RUNS",Path(directory)), \
             patch.object(m2,"preflight",return_value="111111111111"), \
             patch.object(m2.m1,"tf"), \
             patch("builtins.input",return_value="NO"):
            m2.run("us-east-1",False,text_only=True)
            run_dir=next(Path(directory).iterdir())
            import json
            self.assertEqual(json.loads((run_dir/"config.json").read_text())["text_only"],True)
            self.assertEqual(json.loads((run_dir/"infra"/"terraform.auto.tfvars.json").read_text())["ocr_enabled"],False)

    def test_failed_apply_runs_cleanup(self):
        def tf(_dir,action,*args):
            if action=="apply":
                raise RuntimeError("simulated failure")
        with TemporaryDirectory() as directory, \
             patch.object(m2,"RUNS",Path(directory)), \
             patch.object(m2,"preflight",return_value="111111111111"), \
             patch.object(m2.m1,"identity",return_value="111111111111"), \
             patch.object(m2.m1,"tf",side_effect=tf), \
             patch("builtins.input",return_value="APPLY"), \
             patch.object(m2,"verify") as verify, \
             patch.object(m2,"cleanup") as cleanup:
            with self.assertRaisesRegex(RuntimeError,"simulated failure"):
                m2.run("us-east-1",False)
            verify.assert_not_called()
            cleanup.assert_called_once()


if __name__=="__main__":
    unittest.main()
