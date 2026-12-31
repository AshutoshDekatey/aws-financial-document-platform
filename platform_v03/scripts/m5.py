#!/usr/bin/env python3
"""Bounded live Bedrock text extraction evaluation, without deployment.

Uses actual M2 extract/validate functions with in-memory stage artifacts.
Only --allow-live calls Bedrock. Live/diagnostic mode checks STS identity;
neither provisions resources.
"""
import argparse
from copy import deepcopy
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "m5" / "fixtures" / "invoices.json"
sys.path.insert(0, str(ROOT / "m2" / "infra" / "lambda"))
from finance import validate_invoice
import worker

MODEL = "amazon.nova-micro-v1:0"
MAX_CALLS = 8


def fixtures():
    cases = json.loads(FIXTURES.read_text())
    if len(cases) != MAX_CALLS or len({c["id"] for c in cases}) != MAX_CALLS:
        raise ValueError("Unexpected fixture count or duplicate ID")
    if sum(c["expected"] is not None for c in cases) != 5:
        raise ValueError("Expected five positive and three negative fixtures")
    for case in cases:
        keys = {"id", "text", "expected"} | ({"expected_review_reasons"} if case["expected"] is None else set())
        if set(case) != keys or not case["text"].startswith("SYNTHETIC INVOICE\n"):
            raise ValueError("Invalid synthetic fixture")
        if len(case["text"]) > worker.MAX_TEXT:
            raise ValueError("Fixture exceeds extraction contract")
        if case["expected"] is not None:
            validate_invoice(case["expected"], case["text"])
        elif not case["expected_review_reasons"]:
            raise ValueError("Negative fixture must specify expected validation reasons")
    return cases


def fields(invoice):
    """Compare all normalized invoice fields, preserving document line order."""
    result = {k: invoice[k] for k in ("vendor", "invoice_number", "invoice_date", "currency",
                                     "subtotal_minor", "tax_minor", "total_minor")}
    result["line_count"] = len(invoice["line_items"])
    for idx, item in enumerate(invoice["line_items"]):
        for key, value in item.items():
            result[f"line_items.{idx}.{key}"] = format(Decimal(value).normalize(), "f") if key == "quantity" else value
    return result


def compare(expected, observed):
    exp = fields(expected)
    obs = fields(observed) if observed is not None else {}
    names = sorted(exp.keys() | obs.keys())
    mismatches = [k for k in names if k not in exp or k not in obs or exp[k] != obs[k]]
    return {"correct_fields": len(names) - len(mismatches), "compared_fields": len(names),
            "mismatched_fields": mismatches, "exact_match": not mismatches}


class CliBedrock:
    def __init__(self, region):
        self.region = region
        self.calls = 0
        self.responses = 0

    def converse(self, **request):
        if self.calls >= MAX_CALLS:
            raise RuntimeError("Call budget exhausted")
        if request["modelId"] != MODEL or request["inferenceConfig"]["maxTokens"] != 1000:
            raise RuntimeError("Unexpected model or output budget")
        self.calls += 1
        # Use the documented explicit CLI arguments, preserving the exact SDK
        # request from worker.extract. Avoid CLI input-document parsing ambiguity.
        response = cli_json(self.region, "bedrock-runtime", "converse", "--model-id", request["modelId"],
                            "--system", json.dumps(request["system"]),
                            "--messages", json.dumps(request["messages"]),
                            "--inference-config", json.dumps(request["inferenceConfig"]))
        self.responses += 1
        return response


class CliFailure(RuntimeError):
    def __init__(self, code, diagnostic):
        super().__init__(code)
        self.code = code
        self.diagnostic = diagnostic


def safe_diagnostic(stderr):
    """A brief local-only diagnostic; never include raw debug logs or credentials."""
    value = " ".join(stderr.split())[:3000]
    value = re.sub(r"\b\d{12}\b", "[account redacted]", value)
    value = re.sub(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b", "[access key redacted]", value)
    value = re.sub(r"(?i)(secret.?access.?key|session.?token|authorization|password)\s*[:=]\s*\S+", r"\1=[redacted]", value)
    if not value:
        value = "CLI returned no diagnostic text."
    return value[:1000]


def error_code(stderr):
    match = re.search(r"An error occurred\s*\(([A-Za-z0-9_.-]+)\)", stderr, re.I)
    if match:
        return match.group(1)
    lower = stderr.lower()
    if any(t in lower for t in ("unable to locate credentials", "nocredentials", "no credentials")):
        return "NO_CREDENTIALS"
    if any(t in lower for t in ("expired", "sso session", "aws login", "refresh token")):
        return "CREDENTIAL_SESSION_ERROR"
    if any(t in lower for t in ("unknown options", "invalid choice", "invalid json", "error parsing parameter", "required arguments", "arguments are required", "parameter validation")):
        return "CLI_ARGUMENT_ERROR"
    if any(t in lower for t in ("could not connect", "endpoint connection", "certificate verify", "proxy connection")):
        return "CONNECTION_ERROR"
    return "CLI_ERROR"


def cli_json(region, *args):
    env = dict(os.environ, AWS_MAX_ATTEMPTS="1", AWS_RETRY_MODE="standard", AWS_PAGER="")
    try:
        result = subprocess.run(["aws", "--region", region, "--no-cli-pager", "--output", "json",
            "--cli-connect-timeout", "10", "--cli-read-timeout", "50", *args],
            env=env, capture_output=True, text=True, timeout=90)
    except subprocess.TimeoutExpired as exc:
        raise CliFailure("CLI_TIMEOUT", "CLI timed out; request completion or billing is unknown.") from exc
    except OSError as exc:
        raise CliFailure("CLI_UNAVAILABLE", "Could not start AWS CLI.") from exc
    if result.returncode:
        raise CliFailure(error_code(result.stderr), safe_diagnostic(result.stderr))
    try:
        value = json.loads(result.stdout)
        if not isinstance(value, dict):
            raise ValueError("Expected JSON object")
        return value
    except ValueError as exc:
        raise CliFailure("CLI_RESPONSE_INVALID", "AWS CLI did not return a JSON object.") from exc


def diagnose(region):
    """STS credential and local Converse command check; never invokes a model."""
    try:
        identity = cli_json(region, "sts", "get-caller-identity")
        account = identity.get("Account", "")
        if not isinstance(account, str) or not re.fullmatch(r"\d{12}", account):
            raise CliFailure("IDENTITY_INVALID", "STS did not return an account identifier.")
        cli_json(region, "bedrock-runtime", "converse", "--generate-cli-skeleton", "input")
    except CliFailure as exc:
        return {"status": "FAIL", "error_code": exc.code, "diagnostic": exc.diagnostic,
                "bedrock_invocation_attempts": 0}
    return {"status": "PASS", "account_ending": account[-4:], "region": region,
            "bedrock_invocation_attempts": 0, "model_permission_verified": False}


class LocalStages:
    """Only local fixture state; intentionally not a mocked AWS deployment."""
    model = MODEL
    demo_retry = False

    def __init__(self, case, client):
        self.bedrock = client
        self.doc = worker.digest(case["text"].encode())
        self.owner = "m5-local-evaluation"
        self.state = {"owner": self.owner, "claim": {"result": {"document_id": self.doc,
                    "source_key": "incoming/" + case["id"] + ".txt", "source_etag": "local-fixture"}}}
        self.artifacts = {f"work/{self.doc}/text.json": {"text": case["text"], "ocr_used": False}}
        self.terminal = None

    def item(self, doc):
        if doc != self.doc:
            raise ValueError("Unexpected fixture ID")
        return {"owner": self.owner, "status": "PROCESSING"}

    def stored(self, key):
        return deepcopy(self.artifacts.get(key))

    def store(self, key, value):
        if key in self.artifacts:
            raise ValueError("Unexpected repeated publication")
        self.artifacts[key] = deepcopy(value)
        return deepcopy(value)

    def finish(self, doc, owner, status, fields):
        if doc != self.doc or owner != self.owner or status != "ACCEPTED" or self.terminal is not None:
            raise ValueError("Unexpected local terminal state")
        self.terminal = status


def evaluate(case, client):
    expected = validate_invoice(case["expected"], case["text"]) if case["expected"] is not None else None
    expected_status = "ACCEPTED" if expected is not None else "REVIEW_REQUIRED"
    stage = LocalStages(case, client)
    observed = None
    result = {"id": case["id"], "expected_status": expected_status}
    try:
        extract = worker.extract(stage.state, stage)
        stage.state["extraction"] = {"result": extract}
        candidate = stage.stored(f"work/{stage.doc}/candidate.json")
        result["usage"] = {k: candidate.get(k) for k in ("input_tokens", "output_tokens", "stop_reason")}
        if extract["status"] == "EXTRACTED":
            actual = worker.validate(stage.state, stage)
        else:
            actual = extract
        result.update(actual_status=actual["status"], review_reason=actual.get("reason"))
        if actual["status"] == "ACCEPTED":
            if stage.terminal != "ACCEPTED":
                raise ValueError("Local acceptance did not finish")
            observed = stage.stored(actual["output_key"])
        result["candidate"] = candidate.get("candidate")
        result["validated"] = observed
    except Exception as exc:
        result.update(actual_status="ERROR", error_type=type(exc).__name__)
        if isinstance(exc, CliFailure):
            result.update(error_code=exc.code, diagnostic=exc.diagnostic)
        # An operational error is not extraction quality evidence. Stop the
        # suite rather than generating artificial field mismatches.
        result["passed"] = False
        return result
    if expected is not None:
        result.update(compare(expected, observed))
    if expected is None:
        result["expected_review_reasons"] = case["expected_review_reasons"]
        result["passed"] = (result["actual_status"] == expected_status and
                            result.get("review_reason") in case["expected_review_reasons"])
    else:
        result["passed"] = result["actual_status"] == expected_status and result["exact_match"]
    return result


def suite(client):
    cases = fixtures()
    results = []
    for case in cases:
        result = evaluate(case, client)
        results.append(result)
        if result["actual_status"] == "ERROR":
            break
    completed = len(results) == len(cases) and all(c["actual_status"] != "ERROR" for c in results)
    positives = [c for c in results if c["expected_status"] == "ACCEPTED" and c["actual_status"] != "ERROR"]
    negatives = [c for c in results if c["expected_status"] == "REVIEW_REQUIRED"]
    correct = sum(c["correct_fields"] for c in positives)
    total = sum(c["compared_fields"] for c in positives)
    return {"status": "PASS" if completed and all(c["passed"] for c in results) else "FAIL",
            "evaluation_completed": completed, "attempted_cases": len(results),
            "evaluated_cases": sum(c["actual_status"] != "ERROR" for c in results),
            "skipped_cases": len(cases) - len(results),
            "scope": "live_bedrock_text_extraction_local_m2_stage_functions",
            "model_id": MODEL, "dataset_sha256": hashlib.sha256(FIXTURES.read_bytes()).hexdigest(),
            "prompt_sha256": hashlib.sha256(worker.PROMPT.encode()).hexdigest(),
            "positive_exact_matches": sum(c["passed"] for c in positives), "positive_cases": 5,
            "invalid_reviewed": sum(c["passed"] for c in negatives), "invalid_cases": 3,
            "correct_fields": correct, "compared_fields": total, "field_accuracy": correct / total if completed and total else None,
            "total": len(cases), "passed": sum(c["passed"] for c in results),
            "ocr_verified": False, "workflow_retested": False, "cloud_resources_created": 0,
            "cases": results}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--region", default="us-east-1")
    modes = p.add_mutually_exclusive_group()
    modes.add_argument("--allow-live", action="store_true", help="Authorize up to eight billable Bedrock calls")
    modes.add_argument("--diagnose", action="store_true", help="Check credentials and CLI command without model calls")
    p.add_argument("--output", type=Path, default=ROOT / ".runs" / "m5-eval" / "report.json")
    args = p.parse_args()
    cases = fixtures()
    if not args.allow_live and not args.diagnose:
        print("M5_EVAL_PREFLIGHT=" + json.dumps({"status": "PASS", "fixtures": len(cases), "live_calls": 0}))
        return
    if not shutil.which("aws"):
        p.error("AWS CLI v2 is required for live evaluation")
    check = diagnose(args.region)
    print("M5_EVAL_DIAGNOSTIC=" + json.dumps(check, sort_keys=True), flush=True)
    if check["status"] != "PASS":
        raise SystemExit(1)
    if args.diagnose:
        return
    print(f"Running up to {MAX_CALLS} billable {MODEL} Converse calls in {args.region}; no cloud deployments.", flush=True)
    client = CliBedrock(args.region)
    report = suite(client)
    report.update(region=args.region, invocation_attempts=client.calls, model_responses=client.responses)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    compact = {k: v for k, v in report.items() if k != "cases"}
    compact["cases"] = [{k: v for k, v in c.items() if k not in {"candidate", "validated", "diagnostic"}} for c in report["cases"]]
    print("M5_EVAL_ACCEPTANCE=" + json.dumps(compact, sort_keys=True))
    for case in report["cases"]:
        if case.get("diagnostic"):
            print("Local CLI diagnostic:", case["diagnostic"])
    print(f"Detailed synthetic report: {args.output}")
    if report["status"] != "PASS":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
