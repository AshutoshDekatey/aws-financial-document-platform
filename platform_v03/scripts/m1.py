#!/usr/bin/env python3
"""Owner-run M1 provisioning, acceptance and scoped cleanup (no extra dependencies)."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import time

PLATFORM = Path(__file__).resolve().parents[1]
RUNS = PLATFORM / ".runs"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def cmd(args, *, capture=False, check=True):
    return subprocess.run(args, check=check, text=True, capture_output=capture)


def aws(region, *args, check=True):
    result = cmd(["aws", "--region", region, "--no-cli-pager", "--output", "json", *args],
                 capture=True, check=False)
    if result.returncode and check:
        raise RuntimeError(f"AWS {args[0]} {args[1]} failed: {result.stderr.strip()}")
    return result


def aws_json(region, *args):
    return json.loads(aws(region, *args).stdout or "{}")


def identity(region):
    account = aws_json(region, "sts", "get-caller-identity")["Account"]
    require(re.fullmatch(r"[0-9]{12}", account), "Unexpected AWS account identifier.")
    return account


def preflight(region):
    for tool in ("aws", "terraform"):
        require(shutil.which(tool), f"Missing {tool}; see platform_v03/README.md.")
    cmd(["aws", "--version"])
    cmd(["terraform", "version"])
    account = identity(region)
    print(f"Authenticated account ending {account[-4:]}; region={region}; "
          "no resources created. Write permissions not yet verified.")
    return account


def tf(run_dir, *args, capture=False):
    return cmd(["terraform", "-chdir=" + str(run_dir / "infra"), *args], capture=capture)


def upload(region, bucket, key, path):
    aws(region, "s3api", "put-object", "--bucket", bucket, "--key", key,
        "--body", str(path))


def invoke(region, name, key, run_dir):
    payload = run_dir / "request.json"
    response = run_dir / "response.json"
    payload.write_text(json.dumps({"key": key}))
    response.unlink(missing_ok=True)
    metadata = aws_json(region, "lambda", "invoke", "--function-name", name,
                        "--invocation-type", "RequestResponse",
                        "--payload", "fileb://" + str(payload), str(response))
    require(metadata.get("StatusCode") == 200 and not metadata.get("FunctionError"),
            f"Lambda invocation failed: {response.read_text() if response.exists() else metadata}")
    return json.loads(response.read_text())


def verify(region, run_dir, name):
    bucket = name
    raw = b"SYNTHETIC INVOICE\nInvoice: TEST-001\nTotal minor units: 12500 INR\n"
    source = run_dir / "synthetic.txt"
    source.write_bytes(raw)
    empty = run_dir / "empty.txt"
    empty.write_bytes(b" \n")
    first_key = "incoming/invoice.txt"
    upload(region, bucket, first_key, source)
    first = invoke(region, name, first_key, run_dir)
    digest = hashlib.sha256(raw).hexdigest()
    receipt_key = f"receipts/{digest}.json"
    require(first == {"status": "ACCEPTED", "sha256": digest, "receipt_key": receipt_key},
            f"First valid intake failed: {first}")
    receipt = run_dir / "receipt.json"
    aws(region, "s3api", "get-object", "--bucket", bucket, "--key", receipt_key, str(receipt))
    before = receipt.read_bytes()
    require(json.loads(before) == {
        "schema_version": 1, "sha256": digest, "source_key": first_key,
        "byte_count": len(raw), "status": "ACCEPTED",
    }, "Receipt mismatch")
    duplicate = {"status": "DUPLICATE", "sha256": digest, "receipt_key": receipt_key}
    require(invoke(region, name, first_key, run_dir) == duplicate, "Replay not idempotent")
    copy_key = "incoming/second.txt"
    upload(region, bucket, copy_key, source)
    require(invoke(region, name, copy_key, run_dir) == duplicate, "Content deduplication failed")
    bad_key = "incoming/bad.csv"
    upload(region, bucket, bad_key, source)
    require(invoke(region, name, bad_key, run_dir) == {"status": "REJECTED", "reason": "INVALID_KEY"},
            "Unsupported file type was not rejected")
    upload(region, bucket, "incoming/empty.txt", empty)
    require(invoke(region, name, "incoming/empty.txt", run_dir) ==
            {"status": "REJECTED", "reason": "EMPTY_DOCUMENT"}, "Empty document was not rejected")
    aws(region, "s3api", "get-object", "--bucket", bucket, "--key", receipt_key, str(receipt))
    require(receipt.read_bytes() == before, "Replay changed the stored receipt")
    listing = aws_json(region, "s3api", "list-objects-v2", "--bucket", bucket, "--prefix", "receipts/")
    require([x["Key"] for x in listing.get("Contents", [])] == [receipt_key],
            "Expected exactly one receipt")
    access = aws_json(region, "s3api", "get-public-access-block", "--bucket", bucket)
    require(all(access["PublicAccessBlockConfiguration"].get(key) is True for key in
                ("BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets")),
            "S3 public-access protection not verified")
    encryption = aws_json(region, "s3api", "get-bucket-encryption", "--bucket", bucket)
    require(any(r["ApplyServerSideEncryptionByDefault"]["SSEAlgorithm"] == "AES256"
                for r in encryption["ServerSideEncryptionConfiguration"]["Rules"]),
            "S3 SSE-S3 encryption not verified")
    evidence = {
        "status": "PASS", "mode": "LIVE_AWS",
        "checks": {"accepted": True, "replay_same_key": True, "replay_same_content": True,
                   "invalid_type_rejected": True, "empty_rejected": True,
                   "receipt_unchanged": True, "private_bucket": True, "sse_s3": True},
        "receipt_count": 1, "lambda_invocations": 5, "sha256": digest,
    }
    (run_dir / "acceptance.json").write_text(json.dumps(evidence, indent=2) + "\n")
    print("M1_ACCEPTANCE=" + json.dumps(evidence, sort_keys=True))


def confirmed_absent(region, args, expected):
    result = aws(region, *args, check=False)
    return result.returncode != 0 and any(
        f"({code})" in result.stderr for code in expected
    )


def cleanup(run_dir, config):
    region, name = config["region"], config["name"]
    require(identity(region) == config["account_id"],
            "AWS account changed; refusing to destroy. Restore original credentials.")
    # Terraform works ONLY from this run's private state, not the source directory.
    tf(run_dir, "destroy", "-auto-approve", "-input=false")
    state = tf(run_dir, "state", "list", capture=True).stdout.strip()
    require(not state, "Destroy completed but Terraform state still contains resources.")
    # AWS eventual consistency: retry exact-name read checks; 403 is not absence.
    checks = {}
    for _ in range(5):
        checks = {
            "s3_absent": confirmed_absent(region, ["s3api", "head-bucket", "--bucket", name],
                                          ["404", "NoSuchBucket", "NotFound"]),
            "lambda_absent": confirmed_absent(region, ["lambda", "get-function", "--function-name", name],
                                              ["ResourceNotFoundException"]),
            "role_absent": confirmed_absent(region, ["iam", "get-role", "--role-name", name],
                                            ["NoSuchEntity", "NoSuchEntityException"]),
            "logs_absent": not any(g["logGroupName"] == f"/aws/lambda/{name}" for g in
                aws_json(region, "logs", "describe-log-groups", "--log-group-name-prefix",
                         f"/aws/lambda/{name}").get("logGroups", [])),
            "state_empty": True,
        }
        if all(checks.values()):
            break
        time.sleep(3)
    result = {"status": "PASS" if all(checks.values()) else "UNVERIFIED", "checks": checks}
    (run_dir / "cleanup.json").write_text(json.dumps(result, indent=2) + "\n")
    print("M1_CLEANUP=" + json.dumps(result, sort_keys=True))
    require(all(checks.values()), "Cleanup could not be fully confirmed; inspect AWS and retain state.")


def run(region, keep):
    account = preflight(region)
    run_id = secrets.token_hex(8)
    name = "adp-m1-" + run_id
    run_dir = RUNS / run_id
    run_dir.mkdir(parents=True, mode=0o700)
    shutil.copytree(PLATFORM / "infra", run_dir / "infra",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".terraform",
                                                  "*.tfstate*", "*.zip", "*.tfvars*", ".terraform.lock.hcl"))
    config = {"region": region, "account_id": account, "name": name}
    (run_dir / "config.json").write_text(json.dumps(config, indent=2))
    (run_dir / "infra" / "terraform.auto.tfvars.json").write_text(json.dumps(
        {"aws_region": region, "account_id": account, "run_id": run_id}))
    print(f"Run ID: {run_id}\nLocal state: {run_dir / 'infra'}", flush=True)
    tf(run_dir, "init", "-input=false")
    tf(run_dir, "validate")
    tf(run_dir, "plan", "-input=false", "-out=m1.tfplan")
    print("\nReview the plan and account shown above. This creates real AWS resources, "
          "uploads synthetic data, and may incur AWS charges.")
    print("The run-specific bucket and its data will be deleted after testing, "
          "including after a failed apply/test, unless --keep was selected.")
    if input("Type APPLY to authorize this test and its scoped teardown: ").strip() != "APPLY":
        print("Not approved; no apply performed.")
        return
    require(identity(region) == account, "AWS account changed since planning.")
    try:
        tf(run_dir, "apply", "-input=false", "m1.tfplan")
        verify(region, run_dir, name)
    finally:
        resume = f"python3 platform_v03/scripts/m1.py cleanup {run_id}"
        if keep:
            print("Resources retained by --keep. To clean up:", resume)
        else:
            try:
                cleanup(run_dir, config)
            except BaseException:
                print("Cleanup incomplete. Retain local state. Retry:", resume, file=sys.stderr)
                raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["preflight", "run", "cleanup"])
    parser.add_argument("run_id", nargs="?")
    parser.add_argument("--region", default=os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION") or "us-east-1")
    parser.add_argument("--keep", action="store_true", help="Retain sandbox after apply; explicitly clean up later.")
    args = parser.parse_args()
    if args.action == "preflight":
        preflight(args.region)
    elif args.action == "run":
        require(args.run_id is None, "A new run ID is generated automatically.")
        run(args.region, args.keep)
    else:
        require(args.run_id is not None and re.fullmatch(r"[a-f0-9]{16}", args.run_id), "Specify the exact run ID.")
        run_dir = RUNS / args.run_id
        config = json.loads((run_dir / "config.json").read_text())
        require(config["name"] == "adp-m1-" + args.run_id, "Run configuration mismatch.")
        print("Delete only run-specific resources:", config["name"], "in", config["region"])
        if input("Type DESTROY to confirm: ").strip() == "DESTROY":
            cleanup(run_dir, config)
        else:
            print("Not approved; no destroy performed.")


if __name__ == "__main__":
    main()
