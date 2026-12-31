"""Credential-free M5 regressions; never invoke AWS in tests."""
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import m5


class ScriptedBedrock:
    def __init__(self, candidates, stop="end_turn"):
        self.candidates = iter(candidates)
        self.requests = []
        self.stop = stop

    def converse(self, **request):
        self.requests.append(request)
        c = next(self.candidates)
        return {"stopReason": self.stop, "usage": {"inputTokens": 123, "outputTokens": 45},
                "output": {"message": {"content": [{"text": json.dumps(c)}]}}}


def valid_responses():
    # Negative controls test exact missing-field or inconsistent-total behavior.
    data = m5.fixtures()
    responses = [deepcopy(c["expected"]) for c in data[:5]]
    base = deepcopy(data[0]["expected"])
    responses.extend([base | {"invoice_date": None},
                      base | {"line_items": [{"description":"Notebook","quantity":"2","unit_price":"5.00","amount":"10.00"}],
                              "subtotal":"10.00","tax":"1.00","total":"19.00"},
                      base | {"currency": None}])
    return responses


class M5Tests(unittest.TestCase):
    def test_fixture_preflight(self):
        self.assertEqual(len(m5.fixtures()), 8)
        with patch.object(m5.CliBedrock, "converse", side_effect=AssertionError("no live calls")):
            with patch.object(sys, "argv", ["m5.py"]):
                m5.main()

    def test_all_positive_and_negative_paths(self):
        client = ScriptedBedrock(valid_responses())
        r = m5.suite(client)
        self.assertEqual(r["status"], "PASS")
        self.assertEqual(r["positive_exact_matches"], 5)
        self.assertEqual(r["invalid_reviewed"], 3)
        self.assertEqual(r["field_accuracy"], 1)
        self.assertEqual(len(client.requests), 8)
        self.assertEqual(r["cloud_resources_created"], 0)
        self.assertFalse(r["workflow_retested"])
        for request, case in zip(client.requests, m5.fixtures()):
            self.assertEqual(request["modelId"], m5.MODEL)
            self.assertEqual(request["system"], [{"text": m5.worker.PROMPT}])
            self.assertEqual(request["messages"], [{"role":"user", "content":[{"text":case["text"]}]}])
            self.assertEqual(request["inferenceConfig"], {"maxTokens":1000, "temperature":0})

    def test_valid_but_wrong_vendor_fails_objective_gate(self):
        responses = valid_responses()
        responses[0]["vendor"] = "Fabricated Vendor"
        report = m5.suite(ScriptedBedrock(responses))
        self.assertEqual(report["cases"][0]["actual_status"], "ACCEPTED")
        self.assertEqual(report["cases"][0]["mismatched_fields"], ["vendor"])
        self.assertEqual(report["status"], "FAIL")

    def test_missing_field_fabrication_is_not_success(self):
        responses = valid_responses()
        responses[5]["invoice_date"] = "2026-01-01"
        responses[5].update(subtotal="4.00", tax="0.40", total="4.40", line_items=[{
            "description":"Pen", "quantity":"2", "unit_price":"2.00", "amount":"4.00"}])
        report = m5.suite(ScriptedBedrock(responses))
        self.assertEqual(report["cases"][5]["actual_status"], "ACCEPTED")
        self.assertFalse(report["cases"][5]["passed"])

    def test_live_baseline_fabricated_currency_is_rejected(self):
        # Faithful reproduction of the observed candidate, not a new live call.
        candidate = {"vendor":"Unspecified Currency Supplies", "invoice_number":"EVAL-108",
                     "invoice_date":"2026-08-05", "currency":"USD", "subtotal":"8.00",
                     "tax":"0.80", "total":"8.80", "line_items":[{"description":"Folder",
                     "quantity":"2", "unit_price":"4.00", "amount":"8.00"}]}
        r = m5.evaluate(m5.fixtures()[7], ScriptedBedrock([candidate]))
        self.assertEqual(r["actual_status"], "REVIEW_REQUIRED")
        self.assertEqual(r["review_reason"], "SCHEMA_CURRENCY")
        self.assertTrue(r["passed"])
        self.assertIsNone(r["validated"])

    def test_empty_line_items_still_fail_zero_tax_positive(self):
        case = m5.fixtures()[3]
        bad = deepcopy(case["expected"])
        bad["line_items"] = []
        r = m5.evaluate(case, ScriptedBedrock([bad]))
        self.assertEqual(r["review_reason"], "SCHEMA_ITEMS")
        self.assertFalse(r["passed"])
        self.assertIsNone(r["validated"])

    def test_incomplete_model_output_not_credit_for_invalid_input(self):
        case = m5.fixtures()[5]
        r = m5.evaluate(case, ScriptedBedrock([{}], stop="max_tokens"))
        self.assertEqual(r["actual_status"], "REVIEW_REQUIRED")
        self.assertFalse(r["passed"])

    def test_provider_failure_cannot_pass_negative_control(self):
        class Broken:
            def converse(self, **kw):
                raise RuntimeError("offline")
        self.assertEqual(m5.evaluate(m5.fixtures()[5], Broken())["actual_status"], "ERROR")
        self.assertFalse(m5.evaluate(m5.fixtures()[5], Broken())["passed"])
        report = m5.suite(Broken())
        self.assertIsNone(report["field_accuracy"])
        self.assertFalse(report["evaluation_completed"])
        self.assertEqual(report["attempted_cases"], 1)
        self.assertEqual(report["skipped_cases"], 7)
        self.assertEqual(report["compared_fields"], 0)

    def test_numeric_quantity_equivalence_and_extra_line_penalty(self):
        case = m5.fixtures()[0]
        expected = m5.validate_invoice(case["expected"], case["text"])
        other = deepcopy(expected)
        other["line_items"][0]["quantity"] = "3.000"
        self.assertTrue(m5.compare(expected, other)["exact_match"])
        other["line_items"].append(deepcopy(other["line_items"][0]))
        r = m5.compare(expected, other)
        self.assertFalse(r["exact_match"])
        self.assertIn("line_count", r["mismatched_fields"])
        self.assertIn("line_items.1.amount_minor", r["mismatched_fields"])

    def test_cli_call_budget_and_no_retries(self):
        client = m5.CliBedrock("us-east-1")
        request = {"modelId": m5.MODEL, "system": [{"text": m5.worker.PROMPT}],
                   "messages": [{"role": "user", "content": [{"text": "Synthetic"}]}],
                   "inferenceConfig": {"maxTokens": 1000, "temperature": 0}}
        with patch.object(m5.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout="{}", stderr="")) as run:
            for i in range(8):
                client.converse(**request)
            with self.assertRaises(RuntimeError):
                client.converse(**request)
            self.assertEqual(run.call_count, 8)
            args, kwargs = run.call_args
            self.assertIn("bedrock-runtime", args[0])
            for flag, key in (("--system", "system"), ("--messages", "messages"), ("--inference-config", "inferenceConfig")):
                self.assertEqual(json.loads(args[0][args[0].index(flag) + 1]), request[key])
            self.assertEqual(args[0][args[0].index("--model-id") + 1], request["modelId"])
            self.assertEqual(kwargs["env"]["AWS_MAX_ATTEMPTS"], "1")

    def test_cli_failure_stops_before_second_case_and_preserves_diagnostic(self):
        client = m5.CliBedrock("us-east-1")
        with patch.object(m5.subprocess, "run", return_value=SimpleNamespace(
                returncode=1, stdout="", stderr="aws: [ERROR]: An error occurred (AccessDeniedException) when calling Converse for 123456789012")) as run:
            report = m5.suite(client)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(client.calls, 1)
        self.assertEqual(client.responses, 0)
        self.assertEqual(report["status"], "FAIL")
        self.assertIsNone(report["field_accuracy"])
        self.assertEqual(report["cases"][0]["error_code"], "AccessDeniedException")
        self.assertIn("[account redacted]", report["cases"][0]["diagnostic"])

    def test_diagnose_no_model_invocation(self):
        with patch.object(m5, "cli_json", side_effect=[{"Account": "123456789012"}, {}]) as mock:
            r = m5.diagnose("us-east-1")
        self.assertEqual(r["status"], "PASS")
        self.assertEqual(r["account_ending"], "9012")
        self.assertFalse(r["model_permission_verified"])
        self.assertEqual(r["bedrock_invocation_attempts"], 0)
        self.assertEqual(mock.call_args_list[1].args, ("us-east-1", "bedrock-runtime", "converse", "--generate-cli-skeleton", "input"))
        with patch.object(m5, "cli_json", side_effect=m5.CliFailure("NO_CREDENTIALS", "Unable to locate credentials")) as mock:
            r = m5.diagnose("us-east-1")
        self.assertEqual(mock.call_count, 1)
        self.assertEqual(r["status"], "FAIL")

    def test_classify_cli_error_and_redact(self):
        self.assertEqual(m5.error_code("aws: [ERROR]: Unable to locate credentials"), "NO_CREDENTIALS")
        self.assertEqual(m5.error_code("aws: error: the following arguments are required: --model-id"), "CLI_ARGUMENT_ERROR")
        self.assertEqual(m5.error_code("Error parsing parameter --messages"), "CLI_ARGUMENT_ERROR")
        self.assertNotIn("123456789012", m5.safe_diagnostic("Account 123456789012"))


if __name__ == "__main__":
    unittest.main()
