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
        self.assertEqual(m5.suite(Broken())["field_accuracy"], 0)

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
        request = {"modelId": m5.MODEL, "inferenceConfig": {"maxTokens": 1000}}
        with patch.object(m5.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout="{}", stderr="")) as run:
            for i in range(8):
                client.converse(**request)
            with self.assertRaises(RuntimeError):
                client.converse(**request)
            self.assertEqual(run.call_count, 8)
            args, kwargs = run.call_args
            self.assertIn("bedrock-runtime", args[0])
            self.assertEqual(json.loads(args[0][-1]), request)
            self.assertEqual(kwargs["env"]["AWS_MAX_ATTEMPTS"], "1")


if __name__ == "__main__":
    unittest.main()
