#!/usr/bin/env python3
"""Owner-run AWS integration test for M2. The default path destroys its sandbox."""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sys
import time

import m1

PLATFORM = Path(__file__).resolve().parents[1]
RUNS = PLATFORM / ".runs"
MODEL = "amazon.nova-micro-v1:0"
EVENT_PROPAGATION_SECONDS = 310


def require(condition, message):
    m1.require(condition, message)


def preflight(region):
    account = m1.preflight(region)
    available = m1.aws_json(region, "bedrock", "get-foundation-model-availability", "--model-id", MODEL)
    summary = {k: available.get(k) for k in ("regionAvailability","authorizationStatus",
               "entitlementAvailability","agreementAvailability")}
    print("Bedrock availability:", json.dumps(summary), flush=True)
    require(summary["regionAvailability"] == "AVAILABLE", "Nova Micro not available in region; stop before apply.")
    require(summary["authorizationStatus"] == "AUTHORIZED",
            "Bedrock model authorization missing; check AWS account/plan and IAM; do not upgrade automatically.")
    # Amazon models may be automatically enabled on first use. Actual invocation
    # remains the decisive test; no model is invoked in preflight.
    if summary["entitlementAvailability"] != "AVAILABLE":
        print("Model entitlement not yet available; live invocation may be blocked. Review before APPLY.")
    definition=(PLATFORM/"m2"/"infra"/"workflow.asl.json").read_text().replace(
        "${worker_arn}",f"arn:aws:lambda:{region}:{account}:function:adp-m2-preflight")
    asl=m1.aws_json(region,"stepfunctions","validate-state-machine-definition",
                    "--definition",definition,"--type","STANDARD","--severity","ERROR")
    require(asl.get("result")=="OK",f"Native ASL validation failed: {asl.get('diagnostics')}")
    print("Native Step Functions ASL validation: OK; no resources created.",flush=True)
    return account


def make_config(region, account, run_id):
    name = "adp-m2-" + run_id
    return {"region":region, "account_id":account, "name":name,
            "machine":f"arn:aws:states:{region}:{account}:stateMachine:{name}"}


def aws(config, *args):
    return m1.aws_json(config["region"], *args)


def upload(config, key, path, conditional=True, check=True):
    args = ["s3api","put-object","--bucket",config["name"],"--key",key,"--body",str(path)]
    if conditional:
        args += ["--if-none-match","*"]
    return m1.aws(config["region"], *args, check=check)


def wait_for_event(config, key, timeout=240):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rows = aws(config, "stepfunctions","list-executions","--state-machine-arn",config["machine"]).get("executions",[])
        for row in rows:
            detail = aws(config, "stepfunctions","describe-execution","--execution-arn",row["executionArn"])
            event = json.loads(detail.get("input", "{}"))
            if event.get("detail",{}).get("object",{}).get("key") == key:
                return wait_execution(config, row["executionArn"])
        time.sleep(5)
    raise RuntimeError(f"No native EventBridge execution found for {key} after {timeout}s. Check rule, target, DLQ and EventBridge propagation.")


def wait_execution(config, arn, timeout=300):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        detail = aws(config,"stepfunctions","describe-execution","--execution-arn",arn)
        status = detail["status"]
        if status != "RUNNING":
            if status != "SUCCEEDED":
                history = aws(config,"stepfunctions","get-execution-history","--execution-arn",arn)
                failures = [{k:v for k,v in e.items() if k.endswith("FailedEventDetails")}
                            for e in history.get("events",[]) if "Failed" in e["type"]]
                raise RuntimeError(f"Native workflow {status}: {detail.get('error')}; failures: {json.dumps(failures)[-2500:]}")
            return detail, json.loads(detail["output"])
        time.sleep(4)
    raise RuntimeError("Timed out waiting for native Step Functions completion.")


def history(config, detail):
    events = aws(config,"stepfunctions","get-execution-history","--execution-arn",detail["executionArn"])["events"]
    names = [e["stateEnteredEventDetails"]["name"] for e in events if e["type"] == "TaskStateEntered"]
    errors = [v.get("error") for e in events for k,v in e.items()
              if k.endswith("FailedEventDetails") and isinstance(v, dict)]
    return names, errors


def get_json(config, key, run_dir):
    path = run_dir / "artifact.json"
    path.unlink(missing_ok=True)
    aws(config,"s3api","get-object","--bucket",config["name"],"--key",key,str(path))
    return json.loads(path.read_text())


def queue_url(config, suffix):
    return aws(config,"sqs","get-queue-url","--queue-name",config["name"]+suffix)["QueueUrl"]


def invoice_text(vendor, number, quantity, unit, amount, subtotal, tax, total):
    return (f"SYNTHETIC INVOICE\nVendor: {vendor}\nInvoice number: {number}\nInvoice date: 2026-01-01\n"
            f"Currency: USD\nDescription: Office paper\nQuantity: {quantity}\nUnit price: {unit}\n"
            f"Line amount: {amount}\nSubtotal: {subtotal}\nTax: {tax}\nTotal: {total}\n")


def receive_reviews(config, url, expected):
    messages = []
    deadline = time.monotonic() + 40
    while len(messages) < expected and time.monotonic() < deadline:
        response = aws(config,"sqs","receive-message","--queue-url",url,
                       "--max-number-of-messages","10","--wait-time-seconds","2","--visibility-timeout","20")
        for message in response.get("Messages", []):
            messages.append(json.loads(message["Body"]))
            # Consume our own synthetic test messages to unblock the FIFO group.
            aws(config,"sqs","delete-message","--queue-url",url,"--receipt-handle",message["ReceiptHandle"])
    require(len(messages) == expected, f"Expected {expected} review messages, got {len(messages)}")
    extra = aws(config,"sqs","receive-message","--queue-url",url,"--wait-time-seconds","2")
    require(not extra.get("Messages"), "Unexpected extra review message")
    return messages


def case(config, key, path):
    upload(config,key,path)
    result = wait_for_event(config,key)
    print("Native workflow:", key, result[1], flush=True)
    return result


def verify(config, run_dir):
    text_only = config.get("text_only", False)
    print("Waiting 310 seconds for S3 EventBridge notification propagation (AWS documents ~5 minutes).", flush=True)
    for seconds in (60,60,60,60,60,10):
        time.sleep(seconds)
        print(f"EventBridge propagation: waited {seconds}s more.", flush=True)
    name = config["name"]
    valid = run_dir/"retry.txt"
    valid.write_text(invoice_text("Northwind Office","TXT-001","3","10.00","30.00","30.00","3.00","33.00"))
    invalid = run_dir/"bad.txt"
    invalid.write_text(invoice_text("Northwind Office","BAD-003","3","10.00","30.00","30.00","3.00","99.00"))
    image = run_dir/"invoice.png"
    image.write_bytes(base64.b64decode((PLATFORM/"m2"/"fixtures"/"invoice.png.b64").read_text()))
    bad_type = run_dir/"bad.csv"
    bad_type.write_text("not an invoice,synthetic")
    # Bucket policy prevents even a first unconditional incoming upload.
    denied = upload(config,"incoming/unsafe.txt",valid,conditional=False,check=False)
    require(denied.returncode != 0 and "AccessDenied" in denied.stderr,
            f"Unconditional upload was not denied: {denied.stderr[:300]}")
    text_execution, text_result = case(config,"incoming/retry.txt",valid)
    require(text_result["status"]=="ACCEPTED" and text_result["ocr_used"] is False, "Text intake failed")
    text_names, text_errors = history(config,text_execution)
    require("Extract" in text_names and any("TransientStageError" in str(e) for e in text_errors),
            f"Native controlled retry not observed: {text_errors}")
    overwritten = upload(config,"incoming/retry.txt",valid,check=False)
    require(overwritten.returncode != 0 and ("PreconditionFailed" in overwritten.stderr or "412" in overwritten.stderr),
            "Immutable input overwrite did not fail")
    image_execution, image_result = case(config,"incoming/invoice.png",image)
    image_review = None
    if text_only:
        require(image_result["status"]=="REVIEW_REQUIRED" and image_result["reason"]=="OCR_DISABLED_BY_ACCOUNT",
                f"Image was not safely routed to manual review: {image_result}")
        require("Extract" not in history(config,image_execution)[0], "Disabled OCR image entered model stage")
        image_review = image_result
        # Actual second text invoice, not invented OCR output. Preserve two accepted
        # financial documents for the subsequent Glue/Parquet milestone.
        second = run_dir/"invoice2.txt"
        second.write_text(invoice_text("Delta Office Supplies","IMG-002","2","12.50","25.00","25.00","2.50","27.50"))
        _, second_result = case(config,"incoming/invoice2.txt",second)
        require(second_result["status"]=="ACCEPTED" and second_result["ocr_used"] is False,
                "Second text intake failed")
    else:
        require(image_result["status"]=="ACCEPTED" and image_result["ocr_used"] is True,
                "Image OCR/extraction failed")
        second_result = image_result
    _, invalid_result = case(config,"incoming/bad.txt",invalid)
    require(invalid_result["status"]=="REVIEW_REQUIRED" and invalid_result["reason"] in
            {"TOTAL_ARITHMETIC","SOURCE_AMOUNT_MISMATCH","LINE_ARITHMETIC"},
            f"Inconsistent arithmetic not rejected for the expected reason: {invalid_result}")
    unsupported_execution, unsupported = case(config,"incoming/bad.csv",bad_type)
    require(unsupported["status"]=="REVIEW_REQUIRED" and unsupported["reason"]=="UNSUPPORTED_INPUT",
            "Unsupported extension not rejected")
    require("Extract" not in history(config,unsupported_execution)[0], "Unsupported input invoked model")
    before = get_json(config,text_result["output_key"],run_dir)
    image_doc = get_json(config,second_result["output_key"],run_dir)
    for doc, expected in [(before,{"vendor":"Northwind Office","invoice_number":"TXT-001","invoice_date":"2026-01-01","currency":"USD","subtotal_minor":3000,"tax_minor":300,"total_minor":3300,"ocr_used":False}),
                          (image_doc,{"vendor":"Delta Office Supplies","invoice_number":"IMG-002","invoice_date":"2026-01-01" if text_only else "2026-01-02","currency":"USD","subtotal_minor":2500,"tax_minor":250,"total_minor":2750,"ocr_used":not text_only})]:
        require(all(doc.get(k)==v for k,v in expected.items()), f"Extracted record differs from synthetic ground truth: {doc}")
        require(doc["model_id"]==MODEL and len(doc["line_items"])==1, "Expected model and line item")
    require(before["line_items"][0]["amount_minor"]==3000 and before["line_items"][0]["unit_price_minor"]==1000,
            "Text line item mismatch")
    require(image_doc["line_items"][0]["amount_minor"]==2500 and image_doc["line_items"][0]["unit_price_minor"]==1250,
            "Image line item mismatch")
    ids = [text_result["document_id"],second_result["document_id"],invalid_result["document_id"]]
    usage=[]
    for doc in ids:
        candidate=get_json(config,f"work/{doc}/candidate.json",run_dir)
        require(candidate["model_id"]==MODEL and isinstance(candidate.get("input_tokens"),int)
                and candidate["input_tokens"]>0 and isinstance(candidate.get("output_tokens"),int)
                and candidate["output_tokens"]>0, "Live Bedrock token usage missing")
        usage.append({"input_tokens":candidate["input_tokens"],"output_tokens":candidate["output_tokens"]})
    if not text_only:
        normalized=get_json(config,f"work/{image_result['document_id']}/text.json",run_dir)
        require(normalized["ocr_used"] and "IMG-002" in normalized["text"], "Textract output missing image invoice number")
    dup_execution, dup=case(config,"incoming/copy.txt",valid)
    require(dup=={"status":"DUPLICATE","document_id":text_result["document_id"],"original_status":"ACCEPTED"},
            f"Content duplicate claim failed: {dup}")
    require("Extract" not in history(config,dup_execution)[0], "Content duplicate entered model stage")
    replay_event=json.loads(text_execution["input"])
    replay=aws(config,"stepfunctions","start-execution","--state-machine-arn",config["machine"],
               "--name","replay-"+secrets.token_hex(5),"--input",json.dumps(replay_event))
    replay_execution,replay_result=wait_execution(config,replay["executionArn"])
    require(replay_result==dup and "Extract" not in history(config,replay_execution)[0],
            "Identical event replay was not skipped")
    require(get_json(config,text_result["output_key"],run_dir)==before,"Replay altered accepted record")
    table=aws(config,"dynamodb","scan","--table-name",name,"--consistent-read")
    rows={r["document_id"]["S"]:r for r in table["Items"]}
    expected_rows = 5 if text_only else 4
    expected_reviews = 3 if text_only else 2
    require(len(rows)==expected_rows and {r["status"]["S"] for r in rows.values()}=={"ACCEPTED","REVIEW_REQUIRED"},
            f"Unexpected DynamoDB statuses: {[(r['status']['S']) for r in rows.values()]}")
    require(rows[text_result["document_id"]].get("demo_retry",{}).get("S")=="1","Retry marker missing")
    require(sum(r["status"]["S"]=="ACCEPTED" for r in rows.values())==2,"Expected two accepted records")
    listing=aws(config,"s3api","list-objects-v2","--bucket",name,"--prefix","validated/")
    require({o["Key"] for o in listing.get("Contents",[])}=={text_result["output_key"],second_result["output_key"]},
            "Unexpected validated objects")
    review_url=queue_url(config,"-review.fifo")
    review_messages=receive_reviews(config,review_url,expected_reviews)
    expected_messages={(invalid_result["document_id"],"REVIEW_REQUIRED"),(unsupported["document_id"],"REVIEW_REQUIRED")}
    if image_review is not None:
        expected_messages.add((image_review["document_id"],"REVIEW_REQUIRED"))
    require({(m["document_id"],m["status"]) for m in review_messages}==expected_messages,
            "SQS review message IDs/statuses differ")
    delivery_url=queue_url(config,"-delivery")
    delivery_arn=aws(config,"sqs","get-queue-attributes","--queue-url",delivery_url,"--attribute-names","QueueArn")["Attributes"]["QueueArn"]
    targets=aws(config,"events","list-targets-by-rule","--rule",name)["Targets"]
    require(len(targets)==1 and targets[0]["Arn"]==config["machine"] and targets[0]["DeadLetterConfig"]["Arn"]==delivery_arn,
            "Delivery DLQ not configured")
    require(not aws(config,"sqs","receive-message","--queue-url",delivery_url,"--wait-time-seconds","2").get("Messages"),
            "EventBridge delivery DLQ contains failures")
    marker={"status":"PASS","mode":"LIVE_AWS_TEXT_ONLY" if text_only else "LIVE_AWS",
            "native_event_cases":6 if text_only else 5,"manual_replay_cases":1,
            "accepted_documents":2,"review_required":expected_reviews,"duplicate_executions_checked":2,
            "ddb_rows":expected_rows,"bedrock_usage_records":3,"bedrock_tokens":usage,
            "textract_verified":not text_only,"image_review_verified":text_only,
            "controlled_retry_verified":True,"immutable_input_verified":True,
            "review_queue_messages_verified":expected_reviews,"delivery_dlq_configured_empty":True}
    (run_dir/"acceptance.json").write_text(json.dumps(marker,indent=2)+"\n")
    print("M2_ACCEPTANCE="+json.dumps(marker,sort_keys=True),flush=True)


def absent(config, args, codes):
    return m1.confirmed_absent(config["region"],args,codes)


def stop_workflow(config):
    region,name=config["region"],config["name"]
    r=m1.aws(region,"events","disable-rule","--name",name,check=False)
    require(not r.returncode or "ResourceNotFoundException" in r.stderr,"Cannot disable scoped rule: "+r.stderr)
    r=m1.aws(region,"stepfunctions","list-executions","--state-machine-arn",config["machine"],
             "--status-filter","RUNNING",check=False)
    if r.returncode:
        require("StateMachineDoesNotExist" in r.stderr or "ResourceNotFoundException" in r.stderr,
                "Cannot inspect scoped executions: "+r.stderr)
        return
    for e in json.loads(r.stdout).get("executions",[]):
        r=m1.aws(region,"stepfunctions","stop-execution","--execution-arn",e["executionArn"],
                "--cause","Owner sandbox cleanup",check=False)
        require(not r.returncode or "ExecutionDoesNotExist" in r.stderr or "ExecutionNotRunning" in r.stderr,
                "Cannot stop scoped execution: "+r.stderr)


def cleanup(run_dir,config):
    require(m1.identity(config["region"])==config["account_id"],"AWS account changed; refusing cleanup.")
    stop_workflow(config)
    m1.tf(run_dir,"destroy","-auto-approve","-input=false")
    require(not m1.tf(run_dir,"state","list",capture=True).stdout.strip(),"Nonempty state after destroy")
    name=config["name"]
    checks={}
    for _ in range(13):
        checks={
          "state_empty":True,
          "s3_absent":absent(config,["s3api","head-bucket","--bucket",name],["404","NoSuchBucket","NotFound"]),
          "lambda_absent":absent(config,["lambda","get-function","--function-name",name],["ResourceNotFoundException"]),
          "roles_absent":all(absent(config,["iam","get-role","--role-name",name+s],["NoSuchEntity","NoSuchEntityException"]) for s in ("-worker","-workflow","-delivery")),
          "dynamodb_absent":absent(config,["dynamodb","describe-table","--table-name",name],["ResourceNotFoundException"]),
          "workflow_absent":absent(config,["stepfunctions","describe-state-machine","--state-machine-arn",config["machine"]],["StateMachineDoesNotExist","ResourceNotFoundException"]),
          "rule_absent":absent(config,["events","describe-rule","--name",name],["ResourceNotFoundException"]),
          "queues_absent":all(absent(config,["sqs","get-queue-url","--queue-name",name+s],["AWS.SimpleQueueService.NonExistentQueue","QueueDoesNotExist","NonExistentQueue"]) for s in ("-review.fifo","-delivery")),
          "logs_absent":not any(g["logGroupName"]=="/aws/lambda/"+name for g in aws(config,"logs","describe-log-groups","--log-group-name-prefix","/aws/lambda/"+name).get("logGroups",[])),
        }
        if all(checks.values()):
            break
        time.sleep(5)
    marker={"status":"PASS" if all(checks.values()) else "UNVERIFIED","checks":checks}
    (run_dir/"cleanup.json").write_text(json.dumps(marker,indent=2)+"\n")
    print("M2_CLEANUP="+json.dumps(marker,sort_keys=True),flush=True)
    require(all(checks.values()),"Cleanup not fully verified; retain local state")


def run(region,keep,text_only=False):
    account=preflight(region)
    run_id=secrets.token_hex(8)
    run_dir=RUNS/("m2-"+run_id)
    run_dir.mkdir(parents=True,mode=0o700)
    shutil.copytree(PLATFORM/"m2"/"infra",run_dir/"infra",
        ignore=shutil.ignore_patterns("__pycache__","*.pyc",".terraform","*.tfstate*","*.zip","*.tfvars*",".terraform.lock.hcl"))
    config=make_config(region,account,run_id)
    config["text_only"]=text_only
    (run_dir/"config.json").write_text(json.dumps(config,indent=2))
    (run_dir/"infra"/"terraform.auto.tfvars.json").write_text(json.dumps(
        {"aws_region":region,"account_id":account,"run_id":run_id,"model_id":MODEL,"ocr_enabled":not text_only}))
    print("M2 run ID:",run_id,"\nLocal state:",run_dir,flush=True)
    m1.tf(run_dir,"init","-input=false")
    m1.tf(run_dir,"validate")
    m1.tf(run_dir,"plan","-input=false","-out=m2.tfplan")
    print("Review the plan. This real AWS test invokes Bedrock"
          + (" (Textract disabled; images routed for review)" if text_only else " and Textract")
          + " (charges/credits may apply), waits ~5 min for EventBridge, and destroys only this sandbox unless --keep was selected.")
    if input("Type APPLY to authorize test and scoped cleanup: ").strip()!="APPLY":
        print("No apply performed.")
        return
    require(m1.identity(region)==account,"Account changed since plan")
    try:
        m1.tf(run_dir,"apply","-input=false","m2.tfplan")
        verify(config,run_dir)
    finally:
        resume=f"python3 platform_v03/scripts/m2.py cleanup {run_id}"
        if keep:
            print("Stack retained:",resume,flush=True)
        else:
            try:
                cleanup(run_dir,config)
            except BaseException:
                print("Cleanup incomplete; retain state. Retry:",resume,file=sys.stderr)
                raise


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action",choices=["preflight","run","cleanup"])
    parser.add_argument("run_id",nargs="?")
    parser.add_argument("--region",default=os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION") or "us-east-1")
    parser.add_argument("--keep",action="store_true")
    parser.add_argument("--text-only",action="store_true",help="Disable Textract; verify live text extraction and image review instead.")
    args=parser.parse_args()
    if args.action=="preflight":
        preflight(args.region)
    elif args.action=="run":
        require(args.run_id is None,"Run ID is generated automatically.")
        run(args.region,args.keep,args.text_only)
    else:
        require(args.run_id is not None and re.fullmatch("[a-f0-9]{16}",args.run_id),"Specify exact run ID.")
        run_dir=RUNS/("m2-"+args.run_id)
        config=json.loads((run_dir/"config.json").read_text())
        require(config["name"]=="adp-m2-"+args.run_id,"Run mismatch")
        print("Destroy only",config["name"],config["region"])
        if input("Type DESTROY: ").strip()=="DESTROY":
            cleanup(run_dir,config)


if __name__=="__main__":
    main()
