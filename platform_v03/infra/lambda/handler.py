"""M1: bounded text intake and atomic, replay-safe receipt creation."""
import hashlib
import json
import os
import re
import time

MAX_BYTES = 64 * 1024
KEY = re.compile(r"incoming/[A-Za-z0-9][A-Za-z0-9_.-]{0,119}\.txt\Z")


def reject(reason):
    return {"status": "REJECTED", "reason": reason}


def process(event, s3, bucket, sleep=time.sleep):
    if not isinstance(event, dict) or set(event) != {"key"}:
        return reject("INVALID_EVENT")
    key = event["key"]
    if not isinstance(key, str) or not KEY.fullmatch(key):
        return reject("INVALID_KEY")
    obj = s3.get_object(Bucket=bucket, Key=key)
    body = obj["Body"]
    try:
        if obj["ContentLength"] > MAX_BYTES:
            return reject("TOO_LARGE")
        raw = body.read(MAX_BYTES + 1)
    finally:
        body.close()
    if len(raw) > MAX_BYTES:
        return reject("TOO_LARGE")
    try:
        if not raw.decode("utf-8").strip():
            return reject("EMPTY_DOCUMENT")
    except UnicodeDecodeError:
        return reject("INVALID_UTF8")
    digest = hashlib.sha256(raw).hexdigest()
    receipt_key = f"receipts/{digest}.json"
    receipt = {
        "schema_version": 1, "sha256": digest,
        "source_key": key, "byte_count": len(raw),
        "status": "ACCEPTED",
    }
    encoded = json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode()
    result = {"sha256": digest, "receipt_key": receipt_key}
    # Conditional insert, not a read-then-write race. Network/permission
    # failures are surfaced; only an actual S3 precondition failure is a duplicate.
    for attempt in range(3):
        try:
            s3.put_object(Bucket=bucket, Key=receipt_key, Body=encoded,
                          ContentType="application/json", IfNoneMatch="*")
            return {"status": "ACCEPTED", **result}
        except Exception as exc:
            code = str(getattr(exc, "response", {}).get("Error", {}).get("Code", ""))
            if code in {"PreconditionFailed", "412"}:
                return {"status": "DUPLICATE", **result}
            if code not in {"ConditionalRequestConflict", "409"} or attempt == 2:
                raise
            sleep(0.1 * (attempt + 1))
    raise AssertionError("Unreachable")


def lambda_handler(event, context):
    import boto3
    result = process(event, boto3.client("s3"), os.environ["DOCUMENT_BUCKET"])
    # Log status only; do not log document text or credentials.
    print(json.dumps({"event": "document_intake", "status": result["status"]}))
    return result
