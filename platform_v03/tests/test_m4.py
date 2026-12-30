import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/"scripts"))
import m4

spec = importlib.util.spec_from_file_location("fault_etl", ROOT/"m3"/"infra"/"etl.py")
etl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(etl)


def doc(ch, day="2026-01-01", currency="USD"):
    return {"document_id": ch*64, "invoice_date":day, "currency":currency}


class FaultTests(unittest.TestCase):
    def test_fault_disabled_never_writes(self):
        s3 = Mock()
        etl.fault_after_publish(s3, "bucket", "a"*16, 2, doc("b"), False)
        s3.put_object.assert_not_called()

    def test_fault_journal_then_raises(self):
        s3 = Mock()
        with self.assertRaisesRegex(RuntimeError, "M4_CONTROLLED_FAILURE"):
            etl.fault_after_publish(s3, "bucket", "a"*16, 2, doc("b"), True)
        call = s3.put_object.call_args.kwargs
        self.assertEqual(call["Key"],"audit/"+"a"*16+"-fault.json")
        self.assertEqual(json.loads(call["Body"]), {"attempt":"a"*16, "input_records":2,
                        "published_document_id":"b"*64, "phase":"AFTER_PUBLISH_BEFORE_BOOKMARK"})

    def test_partial_exact_one_new_key(self):
        baseline = {etl.key_for(doc("a")):"old"}
        partial = {**baseline, etl.key_for(doc("b")):"new"}
        self.assertEqual(m4.validate_partial(baseline,partial,[doc("b"),doc("c")],"b"*64),etl.key_for(doc("b")))

    def test_partial_rejects_rewritten_old(self):
        baseline = {etl.key_for(doc("a")):"old"}
        partial = {etl.key_for(doc("a")):"changed",etl.key_for(doc("b")):"new"}
        with self.assertRaises(RuntimeError):
            m4.validate_partial(baseline,partial,[doc("b"),doc("c")],"b"*64)

    def test_partial_rejects_missing_and_extra_files(self):
        baseline = {etl.key_for(doc("a")):"old"}
        for partial in [baseline, {**baseline,etl.key_for(doc("b")):"new",etl.key_for(doc("c")):"extra"}]:
            with self.assertRaises(RuntimeError):
                m4.validate_partial(baseline,partial,[doc("b"),doc("c")],"b"*64)

    def test_partial_rejects_unknown_fault_document(self):
        with self.assertRaises(RuntimeError):
            m4.validate_partial({}, {}, [doc("b"),doc("c")],"d"*64)


class OpsTests(unittest.TestCase):
    def setUp(self):
        self.config = m4.make_config("us-east-1","123456789012","a"*16)
        self.now = datetime(2026,12,30,tzinfo=timezone.utc)

    def test_metric_sums_only_returned_datapoints_and_scopes_dimension(self):
        with patch.object(m4,"aws",return_value={"Datapoints":[{"Sum":1},{"Sum":3}]}) as client:
            value = m4.cloudwatch_metric(self.config,"AWS/Lambda","Errors",self.now,
                                       [("FunctionName",self.config["intake"]["name"])])
        self.assertEqual(value,4)
        self.assertIn("Name=FunctionName,Value=adp-m2-"+"a"*16,client.call_args.args)

    def test_alarm_requires_real_state_transition(self):
        with patch.object(m4,"aws",return_value={"AlarmHistoryItems":[{"HistoryData":json.dumps(
                {"oldState":{"stateValue":"ALARM"},"newState":{"stateValue":"OK"}})}]}):
            self.assertFalse(m4.alarm_observed(self.config,"test",self.now))
        with patch.object(m4,"aws",return_value={"AlarmHistoryItems":[{"HistoryData":json.dumps(
                {"oldState":{"stateValue":"OK"},"newState":{"stateValue":"ALARM"}})}]}):
            self.assertTrue(m4.alarm_observed(self.config,"test",self.now))

    def test_audit_detects_owned_resources_only(self):
        name = self.config["ops_name"]
        with patch.object(m4,"aws",side_effect=[{"MetricAlarms":[{"AlarmName":name+"-glue-failure"}]},
                {"DashboardEntries":[{"DashboardName":name}]},
                {"logGroups":[{"logGroupName":"/"+self.config["name"]+"/glue/output"}]}]):
            self.assertEqual(m4.extra_cleanup_checks(self.config),
                {"alarms_absent":False,"dashboard_absent":False,"metric_filter_group_absent":False})
        with patch.object(m4,"aws",side_effect=[{"MetricAlarms":[]},{"DashboardEntries":[{"DashboardName":name+"-other"}]},
                {"logGroups":[]}]):
            self.assertTrue(all(m4.extra_cleanup_checks(self.config).values()))

    def test_overlay_reuses_m2_m3_and_no_existing_state(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td)
            m4.prepare(root)
            self.assertTrue((root/"m2"/"infra"/"workflow.asl.json").is_file())
            self.assertEqual((root/"m3"/"infra"/"main.tf").read_bytes(),
                             (ROOT/"m3"/"infra"/"main.tf").read_bytes())
            self.assertTrue((root/"m3"/"infra"/"observability.tf").is_file())
            self.assertFalse(list(root.rglob("*.tfstate")))

    def test_declining_apply_does_not_touch_cloud(self):
        with tempfile.TemporaryDirectory() as td, patch.object(m4,"RUNS",Path(td)), \
             patch.object(m4,"preflight",return_value=self.config["account_id"]), \
             patch.object(m4.m1,"tf") as tf, patch.object(m4,"verify") as verify, \
             patch.object(m4,"cleanup") as cleanup, patch("builtins.input",return_value="NO"):
            m4.run("us-east-1",False)
            self.assertEqual([c.args[1] for c in tf.call_args_list],["init","validate","plan"])
            verify.assert_not_called()
            cleanup.assert_not_called()

    def test_apply_failure_calls_scoped_cleanup(self):
        with tempfile.TemporaryDirectory() as td, patch.object(m4,"RUNS",Path(td)), \
             patch.object(m4,"preflight",return_value=self.config["account_id"]), \
             patch.object(m4.m1,"identity",return_value=self.config["account_id"]), \
             patch.object(m4.m1,"tf",side_effect=[None,None,None,RuntimeError("apply failed")]), \
             patch.object(m4,"cleanup") as cleanup, patch("builtins.input",return_value="APPLY"):
            with self.assertRaisesRegex(RuntimeError,"apply failed"):
                m4.run("us-east-1",False)
            cleanup.assert_called_once()
            run_dir, config = cleanup.call_args.args
            self.assertEqual(run_dir.name,"m4-"+config["run_id"])
            self.assertEqual(config["account_id"],self.config["account_id"])


if __name__ == "__main__":
    unittest.main()
