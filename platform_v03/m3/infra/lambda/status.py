"""Read-only IAM-authenticated document status API; no raw documents returned."""
import json
import os
import re


def response(code, body):
    return {"statusCode": code, "headers": {"content-type": "application/json",
                                            "cache-control": "no-store"},
            "body": json.dumps(body, separators=(",", ":"))}


def process(event, ddb, table):
    if event.get("requestContext", {}).get("http", {}).get("method") != "GET":
        return response(405, {"error":"METHOD_NOT_ALLOWED"})
    doc=(event.get("pathParameters") or {}).get("document_id")
    if not isinstance(doc,str) or not re.fullmatch("[a-f0-9]{64}",doc):
        return response(400, {"error":"INVALID_DOCUMENT_ID"})
    item=ddb.get_item(TableName=table, Key={"document_id":{"S":doc}},
                      ConsistentRead=True).get("Item")
    if not item:
        return response(404, {"error":"DOCUMENT_NOT_FOUND"})
    result={"document_id":doc, "status":item["status"]["S"]}
    # Explicit allowlist; never expose owner ARN or other internal item fields.
    for k in ("output_key","model_id","reason","source_key"):
        if "S" in item.get(k,{}):
            result[k]=item[k]["S"]
    if "S" in item.get("ocr_used",{}):
        result["ocr_used"]=item["ocr_used"]["S"]=="true"
    return response(200,result)


def lambda_handler(event, context):
    import boto3
    return process(event,boto3.client("dynamodb"),os.environ["DOCUMENT_TABLE"])
