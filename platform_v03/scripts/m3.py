#!/usr/bin/env python3
"""Owner-run M3 integration: real M2 events -> Glue/Spark -> Athena + status API."""
import argparse
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sys
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler

import m1
import m2

PLATFORM = Path(__file__).resolve().parents[1]
RUNS = PLATFORM / ".runs"
TABLE = "financial_documents"
require = m1.require
TERMINAL = {"SUCCEEDED","FAILED","TIMEOUT","STOPPED","ERROR","EXPIRED"}


def aws(config, *args):
    return m1.aws_json(config["region"], *args)


def preflight(region):
    account = m2.preflight(region)
    for args in [("glue","get-jobs"), ("athena","list-work-groups"),
                 ("apigatewayv2","get-apis")]:
        m1.aws_json(region,*args,"--no-paginate")
        print("Read control plane:", args[0], "OK",flush=True)
    print("Glue ETL execution, Athena queries, API creation and writes remain unverified. "
          "Do not upgrade your AWS plan merely to complete this test.",flush=True)
    return account


def make_config(region, account, run_id):
    return {"region":region,"account_id":account,"run_id":run_id,
            "name":"adp-m3-"+run_id,"database":"adp_m3_"+run_id,
            "intake":m2.make_config(region,account,run_id)}


def ingest(config, run_dir, number, vendor, qty, unit, subtotal, tax, total, day, currency, *, source_name=None):
    text = m2.invoice_text(vendor,number,qty,unit,subtotal,subtotal,tax,total)
    text = text.replace("Invoice date: 2026-01-01","Invoice date: "+day).replace("Currency: USD","Currency: "+currency)
    path = run_dir / (number+".txt")
    path.write_text(text)
    _, result = m2.case(config["intake"],"incoming/"+(source_name or number+".txt"),path)
    require(result["status"]=="ACCEPTED" and result["ocr_used"] is False,
            "Live M2 text extraction not accepted")
    doc = m2.get_json(config["intake"],result["output_key"],run_dir)
    from decimal import Decimal
    expected={"vendor":vendor,"invoice_number":number,"invoice_date":day,"currency":currency,
              "subtotal_minor":int(Decimal(subtotal)*100),"tax_minor":int(Decimal(tax)*100),
              "total_minor":int(Decimal(total)*100),"ocr_used":False,"model_id":m2.MODEL}
    require(all(doc[k]==v for k,v in expected.items()) and len(doc["line_items"])==1,
            "Extraction differs from synthetic ground truth: "+str(doc))
    require(doc["document_id"]==result["document_id"],"M2 document ID mismatch")
    return doc


def glue_run(config, run_dir, expected_docs):
    attempt=secrets.token_hex(8)
    response=aws(config,"glue","start-job-run","--job-name",config["name"],
                 "--arguments",json.dumps({"--attempt":attempt}))
    run=response["JobRunId"]
    print("Glue run:",run,flush=True)
    deadline=time.monotonic()+780
    while time.monotonic()<deadline:
        info=aws(config,"glue","get-job-run","--job-name",config["name"],"--run-id",run)["JobRun"]
        state=info["JobRunState"]
        print("Glue:",state,flush=True)
        if state in TERMINAL:
            require(state=="SUCCEEDED", f"Glue {state}: {info.get('ErrorMessage','')}")
            break
        time.sleep(20)
    else:
        raise RuntimeError("Glue timed out waiting for completion; scoped cleanup will stop it")
    audit=m2.get_json(config["intake"],f"audit/{attempt}.json",run_dir)
    require(audit=={"attempt":attempt,"input_records":len(expected_docs),
                    "published_records":len(expected_docs),
                    "document_ids":sorted(d["document_id"] for d in expected_docs)},
            "Glue incremental source/published audit mismatch: "+str(audit))
    bookmark=aws(config,"glue","get-job-bookmark","--job-name",config["name"]).get("JobBookmarkEntry",{})
    require(bookmark.get("JobName")==config["name"] and bookmark.get("RunId")==run
            and bool(bookmark.get("JobBookmark")),"Native bookmark did not advance to successful run")
    return audit["input_records"]


def query(config, sql):
    q=aws(config,"athena","start-query-execution","--query-string",sql,
          "--query-execution-context","Database="+config["database"],"--work-group",config["name"])["QueryExecutionId"]
    deadline=time.monotonic()+180
    while time.monotonic()<deadline:
        detail=aws(config,"athena","get-query-execution","--query-execution-id",q)["QueryExecution"]
        state=detail["Status"]["State"]
        if state in {"SUCCEEDED","FAILED","CANCELLED"}:
            require(state=="SUCCEEDED","Athena "+state+": "+detail["Status"].get("StateChangeReason",""))
            break
        time.sleep(3)
    else:
        raise RuntimeError("Athena query timeout; scoped cleanup will stop it")
    rows=aws(config,"athena","get-query-results","--query-execution-id",q)["ResultSet"]["Rows"]
    return [tuple(c.get("VarCharValue") for c in r["Data"]) for r in rows[1:]]


def expected_keys(docs):
    return {f"curated/invoice_date={d['invoice_date']}/currency={d['currency']}/{d['document_id']}.parquet" for d in docs}


def analytics(config, docs):
    objects=aws(config,"s3api","list-objects-v2","--bucket",config["intake"]["name"],"--prefix","curated/").get("Contents",[])
    etags={o["Key"]:o["ETag"] for o in objects}
    require(set(etags)==expected_keys(docs),"Unexpected/missing canonical Parquet objects")
    partitions=aws(config,"glue","get-partitions","--database-name",config["database"],"--table-name",TABLE)["Partitions"]
    groups={(d["invoice_date"],d["currency"]) for d in docs}
    require({tuple(p["Values"]) for p in partitions}==groups,"Catalog partitions mismatch")
    aggregate=query(config,"SELECT invoice_date, currency, count(*), sum(subtotal_minor), "
                    "sum(tax_minor), sum(total_minor) FROM "+TABLE+" GROUP BY 1,2 ORDER BY 1,2")
    expected=[]
    for day,currency in sorted(groups):
        same=[d for d in docs if (d["invoice_date"],d["currency"])==(day,currency)]
        expected.append((day,currency,str(len(same)),*(str(sum(d[k] for d in same))
                                for k in ("subtotal_minor","tax_minor","total_minor"))))
    require(aggregate==expected,f"Athena aggregates differ: {aggregate} != {expected}")
    actual=query(config,"SELECT document_id, vendor, invoice_number, invoice_date, currency, "
                 "subtotal_minor, tax_minor, total_minor, line_count, ocr_used FROM "+TABLE+" ORDER BY document_id")
    expect=sorted(tuple(str(d[k]) for k in ("document_id","vendor","invoice_number","invoice_date",
                        "currency","subtotal_minor","tax_minor","total_minor"))+("1","false") for d in docs)
    require(actual==expect,"Athena document rows differ from M2 validated records")
    print("Athena grouped totals (minor units):",aggregate,flush=True)
    return etags,aggregate


def signature_headers(url, region, credentials, now):
    """Sign this fixed GET route using AWS CLI's temporary credential provider."""
    parts=urlsplit(url)
    require(parts.scheme=="https" and parts.hostname and not parts.query
            and re.fullmatch(r"/documents/(?:[a-f0-9]{64}|invalid)",parts.path)
            and parts.netloc==parts.hostname
            and parts.hostname.endswith(".execute-api."+region+".amazonaws.com"),
            "Unexpected API endpoint; refusing to sign")
    date=now.strftime("%Y%m%d")
    stamp=now.strftime("%Y%m%dT%H%M%SZ")
    headers={"host":parts.netloc,"x-amz-date":stamp}
    if credentials.get("SessionToken"):
        headers["x-amz-security-token"]=credentials["SessionToken"]
    signed=";".join(sorted(headers))
    canonical="GET\n"+parts.path+"\n\n"+"".join(k+":"+headers[k]+"\n" for k in sorted(headers))+"\n"+signed+"\n"+hashlib.sha256(b"").hexdigest()
    scope=f"{date}/{region}/execute-api/aws4_request"
    msg="AWS4-HMAC-SHA256\n"+stamp+"\n"+scope+"\n"+hashlib.sha256(canonical.encode()).hexdigest()
    key=("AWS4"+credentials["SecretAccessKey"]).encode()
    for value in (date,region,"execute-api","aws4_request"):
        key=hmac.new(key,value.encode(),hashlib.sha256).digest()
    sig=hmac.new(key,msg.encode(),hashlib.sha256).hexdigest()
    headers["Authorization"]=(f"AWS4-HMAC-SHA256 Credential={credentials['AccessKeyId']}/{scope}, "
                             f"SignedHeaders={signed}, Signature={sig}")
    return headers


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def http_get(url, headers):
    try:
        with build_opener(NoRedirect()).open(Request(url,headers=headers),timeout=25) as result:
            return result.status,json.loads(result.read())
    except HTTPError as exc:
        try:
            return exc.code,json.loads(exc.read())
        except ValueError:
            return exc.code,{}


def verify_api(config, doc):
    url=config["api_endpoint"]+"/documents/"+doc["document_id"]
    # The process format uses the same AWS CLI credential chain, including
    # aws login/SSO. Do not print/cache/persist its output.
    raw=m1.cmd(["aws","configure","export-credentials","--format","process"],capture=True,check=False)
    require(raw.returncode==0,"Unable to resolve CLI credentials for signing the API request")
    credentials=json.loads(raw.stdout)
    del raw
    def call(id):
        path=config["api_endpoint"]+"/documents/"+id
        return http_get(path,signature_headers(path,config["region"],credentials,datetime.now(timezone.utc)))
    code,body=call(doc["document_id"])
    require(code==200 and body.get("document_id")==doc["document_id"]
            and body.get("status")=="ACCEPTED" and body.get("ocr_used") is False
            and body.get("output_key")==f"validated/{doc['document_id']}.json" and "owner" not in body,
            f"Signed status API failed: HTTP {code} {body}")
    require(http_get(url,{})[0] in {401,403},"Unsigned request was not denied")
    require(call("0"*64)==(404,{"error":"DOCUMENT_NOT_FOUND"}),"Unknown ID status mismatch")
    require(call("invalid")== (400,{"error":"INVALID_DOCUMENT_ID"}),"Invalid ID status mismatch")
    print("IAM-signed, unsigned, unknown and invalid status requests verified.",flush=True)


def verify(config,run_dir):
    print("Waiting 310 seconds for native S3 EventBridge notification propagation.",flush=True)
    for seconds in (60,60,60,60,60,10):
        time.sleep(seconds)
        print("EventBridge propagation wait:",seconds,flush=True)
    a=ingest(config,run_dir,"TXT-001","Northwind Office","3","10.00","30.00","3.00","33.00","2026-01-01","USD")
    b=ingest(config,run_dir,"TXT-002","Delta Office Supplies","2","12.50","25.00","2.50","27.50","2026-01-01","USD")
    counts=[glue_run(config,run_dir,[a,b])]
    first,_=analytics(config,[a,b])
    c=ingest(config,run_dir,"TXT-003","Harbor Stationery","4","5.00","20.00","2.00","22.00","2026-01-02","EUR")
    counts.append(glue_run(config,run_dir,[c]))
    second,groups=analytics(config,[a,b,c])
    require(all(second[k]==v for k,v in first.items()),"Incremental job rewrote old files")
    aws(config,"glue","reset-job-bookmark","--job-name",config["name"])
    counts.append(glue_run(config,run_dir,[a,b,c]))
    replay,replayed_groups=analytics(config,[a,b,c])
    require(set(second)==set(replay) and groups==replayed_groups,"Full bookmark reset changed canonical state")
    verify_api(config,a)
    marker={"status":"PASS","mode":"LIVE_AWS_TEXT_ONLY","real_validated_documents":3,
            "glue_input_records":counts,"native_bookmark_verified":True,"incremental_old_files_unchanged":True,
            "replay_no_duplicates":True,"catalog_partitions":2,"athena_totals":[list(x) for x in groups],
            "iam_status_api_verified":True,"unsigned_denied":True,"textract_verified":False}
    (run_dir/"acceptance.json").write_text(json.dumps(marker,indent=2)+"\n")
    print("M3_ACCEPTANCE="+json.dumps(marker,sort_keys=True),flush=True)


def stop_compute(config):
    region=config["region"]
    name=config["name"]
    m2.stop_workflow(config["intake"])
    deadline=time.monotonic()+180
    while True:
        r=m1.aws(region,"glue","get-job-runs","--job-name",name,check=False)
        if r.returncode:
            require("(EntityNotFoundException)" in r.stderr,"Glue cleanup inspect failed: "+r.stderr)
            break
        active=[x for x in json.loads(r.stdout).get("JobRuns",[]) if x["JobRunState"] not in TERMINAL]
        if not active:
            break
        stop=[x["Id"] for x in active if x["JobRunState"]!="STOPPING"]
        if stop:
            result=aws(config,"glue","batch-stop-job-run","--job-name",name,"--job-run-ids",*stop)
            require(not result.get("Errors"),"Glue stop error: "+str(result.get("Errors")))
        require(time.monotonic()<deadline,"Glue runs still active; retry scoped cleanup")
        time.sleep(5)
    # Use the run's exact workgroup; do not cancel other users' queries.
    workgroups=aws(config,"athena","list-work-groups").get("WorkGroups",[])
    if any(w["Name"]==name for w in workgroups):
        for q in aws(config,"athena","list-query-executions","--work-group",name).get("QueryExecutionIds",[]):
            status=aws(config,"athena","get-query-execution","--query-execution-id",q)["QueryExecution"]["Status"]["State"]
            if status in {"RUNNING","QUEUED"}:
                aws(config,"athena","stop-query-execution","--query-execution-id",q)


def cleanup(run_dir,config, *, extra_checks=None, marker_name="M3_CLEANUP"):
    require(m1.identity(config["region"])==config["account_id"],"Account changed; refusing cleanup")
    stop_compute(config)
    m1.tf(run_dir/"m3","destroy","-auto-approve","-input=false")
    require(not m1.tf(run_dir/"m3","state","list",capture=True).stdout.strip(),"Nonempty state after destroy")
    n=config["name"]; i=config["intake"]["name"]
    def absent(args,codes):
        return m1.confirmed_absent(config["region"],args,codes)
    checks={}
    for _ in range(13):
        checks={
            "state_empty":True,
            "s3_absent":absent(["s3api","head-bucket","--bucket",i],["404","NoSuchBucket","NotFound"]),
            "lambdas_absent":all(absent(["lambda","get-function","--function-name",x],["ResourceNotFoundException"]) for x in (i,n+"-status")),
            "roles_absent":all(absent(["iam","get-role","--role-name",x],["NoSuchEntity","NoSuchEntityException"]) for x in (i+"-worker",i+"-workflow",i+"-delivery",n+"-api",n+"-glue")),
            "dynamodb_absent":absent(["dynamodb","describe-table","--table-name",i],["ResourceNotFoundException"]),
            "workflow_absent":absent(["stepfunctions","describe-state-machine","--state-machine-arn",config["intake"]["machine"]],["StateMachineDoesNotExist","ResourceNotFoundException"]),
            "rule_absent":absent(["events","describe-rule","--name",i],["ResourceNotFoundException"]),
            "queues_absent":all(absent(["sqs","get-queue-url","--queue-name",i+s],["AWS.SimpleQueueService.NonExistentQueue","QueueDoesNotExist","NonExistentQueue"]) for s in ("-review.fifo","-delivery")),
            "glue_job_absent":absent(["glue","get-job","--job-name",n],["EntityNotFoundException"]),
            "catalog_absent":absent(["glue","get-database","--name",config["database"]],["EntityNotFoundException"]),
            "athena_absent":not any(w["Name"]==n for w in aws(config,"athena","list-work-groups").get("WorkGroups",[])),
            "api_absent":not any(a["Name"]==n for a in aws(config,"apigatewayv2","get-apis").get("Items",[])),
            "logs_absent":all(not aws(config,"logs","describe-log-groups","--log-group-name-prefix",prefix).get("logGroups",[])
                              for prefix in ("/aws/lambda/"+i,"/aws/lambda/"+n,"/"+n+"/glue")),
        }
        if extra_checks is not None:
            checks.update(extra_checks(config))
        if all(checks.values()):
            break
        time.sleep(5)
    marker={"status":"PASS" if all(checks.values()) else "UNVERIFIED","checks":checks}
    (run_dir/"cleanup.json").write_text(json.dumps(marker,indent=2)+"\n")
    print(marker_name+"="+json.dumps(marker,sort_keys=True),flush=True)
    require(all(checks.values()),"Cleanup not fully verified; retain local state")


def run(region,keep):
    account=preflight(region)
    run_id=secrets.token_hex(8)
    run_dir=RUNS/("m3-"+run_id)
    run_dir.mkdir(parents=True,mode=0o700)
    config=make_config(region,account,run_id)
    for component in ("m2","m3"):
        shutil.copytree(PLATFORM/component/"infra",run_dir/component/"infra",
            ignore=shutil.ignore_patterns("__pycache__","*.pyc",".terraform","*.tfstate*","*.zip","*.tfvars*",".terraform.lock.hcl"))
    config_path=run_dir/"config.json"
    config_path.write_text(json.dumps(config,indent=2))
    (run_dir/"m3"/"infra"/"terraform.auto.tfvars.json").write_text(json.dumps(
        {"aws_region":region,"account_id":account,"run_id":run_id}))
    print("M3 run ID:",run_id,"\nLocal state:",run_dir,flush=True)
    for args in (("init","-input=false"),("validate",),("plan","-input=false","-out=m3.tfplan")):
        m1.tf(run_dir/"m3",*args)
    print("Review the plan: real M2 text extraction plus three Glue Spark runs (2 G.1X "
          "workers, max 10 min each), small Athena queries and IAM-authenticated API. "
          "AWS charges or credits apply; no recurring schedules. This is not a price cap. "
          "Default teardown deletes only this run's resources.",flush=True)
    if input("Type APPLY to authorize test and scoped cleanup: ").strip()!="APPLY":
        print("No apply performed.")
        return
    require(m1.identity(region)==account,"Account changed since plan")
    try:
        m1.tf(run_dir/"m3","apply","-input=false","m3.tfplan")
        outputs=json.loads(m1.tf(run_dir/"m3","output","-json",capture=True).stdout)
        config["api_endpoint"]=outputs["api_endpoint"]["value"]
        config_path.write_text(json.dumps(config,indent=2))
        verify(config,run_dir)
    finally:
        resume=f"python3 platform_v03/scripts/m3.py cleanup {run_id}"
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
    args=parser.parse_args()
    if args.action=="preflight":
        preflight(args.region)
    elif args.action=="run":
        require(args.run_id is None,"Run ID generated automatically")
        run(args.region,args.keep)
    else:
        require(args.run_id and re.fullmatch("[a-f0-9]{16}",args.run_id),"Specify exact run ID")
        run_dir=RUNS/("m3-"+args.run_id)
        config=json.loads((run_dir/"config.json").read_text())
        require(config=={**make_config(config["region"],config["account_id"],args.run_id),
                         **({"api_endpoint":config["api_endpoint"]} if "api_endpoint" in config else {})},
                "Run configuration mismatch")
        print("Destroy only",config["name"],config["intake"]["name"],config["region"])
        if input("Type DESTROY: ").strip()=="DESTROY":
            cleanup(run_dir,config)


if __name__=="__main__":
    main()
