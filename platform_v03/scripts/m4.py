#!/usr/bin/env python3
"""Owner-run M4: fault recovery and real CloudWatch evidence (no unattended deploy)."""
import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sys
import time

import m1
import m2
import m3

PLATFORM = Path(__file__).resolve().parents[1]
RUNS = PLATFORM / ".runs"
require = m1.require
aws = m3.aws
FAULT = "M4_CONTROLLED_FAILURE"
ALARM_SUFFIXES = ("-glue-failure", "-lambda-errors", "-workflow-failed")


def make_config(region, account, run_id):
    return {**m3.make_config(region, account, run_id), "ops_name": "adp-m4-" + run_id,
            "namespace": "FinancialDocumentSandbox/" + run_id}


def prepare(run_dir):
    """Use the same M2/M3 root and one state; overlay only monitoring resources."""
    for component in ("m2", "m3"):
        shutil.copytree(PLATFORM / component / "infra", run_dir / component / "infra",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".terraform",
                            "*.tfstate*", "*.zip", "*.tfvars*", ".terraform.lock.hcl"))
    shutil.copyfile(PLATFORM / "m4" / "infra" / "observability.tf",
                    run_dir / "m3" / "infra" / "observability.tf")


def preflight(region):
    account = m3.preflight(region)
    m1.aws_json(region, "cloudwatch", "describe-alarms", "--max-records", "1", "--no-paginate")
    m1.aws_json(region, "cloudwatch", "list-dashboards", "--no-paginate")
    print("CloudWatch read preflight OK; metric ingestion and create permissions unverified.", flush=True)
    return account


def bookmark(config):
    result = aws(config, "glue", "get-job-bookmark", "--job-name", config["name"])["JobBookmarkEntry"]
    require(result.get("JobName") == config["name"] and result.get("JobBookmark"),
            "Missing committed source bookmark")
    return result


def curated_objects(config):
    return {o["Key"]: o["ETag"] for o in aws(config, "s3api", "list-objects-v2",
              "--bucket", config["intake"]["name"], "--prefix", "curated/").get("Contents", [])}


def validate_partial(baseline, partial, docs, fault_doc):
    new_keys = m3.expected_keys(docs)
    matched = m3.expected_keys([d for d in docs if d["document_id"] == fault_doc])
    require(len(matched) == 1 and matched <= new_keys, "Fault journal named an unexpected document")
    require(set(partial) == set(baseline) | matched,
            "Expected precisely one newly published canonical object after fault")
    require(all(partial[k] == v for k, v in baseline.items()),
            "Fault changed an already committed invoice")
    return next(iter(matched))


def fail_glue(config, run_dir, new_docs):
    attempt = secrets.token_hex(8)
    run = aws(config, "glue", "start-job-run", "--job-name", config["name"],
              "--arguments", json.dumps({"--attempt": attempt, "--demo_fault_after_publish": "1"}))["JobRunId"]
    print("Controlled Glue fault run:", run, flush=True)
    deadline = time.monotonic() + 780
    while time.monotonic() < deadline:
        info = aws(config, "glue", "get-job-run", "--job-name", config["name"], "--run-id", run)["JobRun"]
        status = info["JobRunState"]
        print("Fault Glue:", status, flush=True)
        if status in m3.TERMINAL:
            require(status == "FAILED", "Expected controlled Glue failure, got " + status)
            break
        time.sleep(20)
    else:
        raise RuntimeError("Timed out waiting for controlled Glue failure")
    marker = m2.get_json(config["intake"], f"audit/{attempt}-fault.json", run_dir)
    require(marker == {"attempt": attempt, "input_records": len(new_docs),
                        "published_document_id": marker.get("published_document_id"),
                        "phase": "AFTER_PUBLISH_BEFORE_BOOKMARK"}
            and marker["published_document_id"] in {d["document_id"] for d in new_docs},
            "Fault was not reached at the expected publication boundary")
    # Must NOT have emitted the successful job audit.
    require(m1.confirmed_absent(config["region"], ["s3api", "head-object", "--bucket",
            config["intake"]["name"], "--key", f"audit/{attempt}.json"], ["404", "NoSuchKey", "NotFound"]),
            "Failed Glue run emitted a success audit or audit absence could not be confirmed")
    print("Fault journal:", marker, flush=True)
    return attempt, marker["published_document_id"]


def cloudwatch_metric(config, namespace, name, start, dimensions=()):
    args = ["cloudwatch", "get-metric-statistics", "--namespace", namespace,
            "--metric-name", name, "--start-time", start.isoformat(),
            "--end-time", datetime.now(timezone.utc).isoformat(), "--period", "60", "--statistics", "Sum"]
    if dimensions:
        args += ["--dimensions", *[f"Name={k},Value={v}" for k, v in dimensions]]
    response = aws(config, *args)
    return sum(float(x["Sum"]) for x in response.get("Datapoints", []))


def alarm_observed(config, name, start):
    history = aws(config, "cloudwatch", "describe-alarm-history", "--alarm-name", name,
                  "--history-item-type", "StateUpdate", "--start-date", start.isoformat())
    return any(json.loads(x["HistoryData"]).get("newState", {}).get("stateValue") == "ALARM"
               for x in history.get("AlarmHistoryItems", []))


def verify_monitoring(config, attempt, start):
    name = config["ops_name"]
    names = [name + s for s in ALARM_SUFFIXES]
    alarms = aws(config, "cloudwatch", "describe-alarms", "--alarm-names", *names)["MetricAlarms"]
    require({a["AlarmName"] for a in alarms} == set(names) and
            all(a["ActionsEnabled"] is False and a["TreatMissingData"] == "notBreaching" for a in alarms),
            "Alarm scope or action settings mismatch")
    glue_alarm = next(a for a in alarms if a["AlarmName"] == names[0])
    require(glue_alarm["Namespace"] == config["namespace"] and glue_alarm["MetricName"] == "GlueControlledFailure",
            "Glue alarm is not bound to this run's log-derived metric")
    dashboard = aws(config, "cloudwatch", "get-dashboard", "--dashboard-name", name)
    widgets = json.loads(dashboard["DashboardBody"])["widgets"]
    require(len(widgets) == 5 and sum(w["type"] == "alarm" for w in widgets) == 1,
            "Expected four metric widgets and an alarm widget")
    alarm_arns = next(w["properties"]["alarms"] for w in widgets if w["type"] == "alarm")
    require(set(alarm_arns) == {a["AlarmArn"] for a in alarms}, "Dashboard references unrelated alarms")
    deadline = time.monotonic() + 480
    result = {}
    while time.monotonic() < deadline:
        logs = aws(config, "logs", "filter-log-events", "--log-group-name", "/"+config["name"]+"/glue/output",
                   "--filter-pattern", '"'+FAULT+'"')
        log_observed = any(FAULT+" "+attempt in e["message"] for e in logs.get("events", []))
        custom = cloudwatch_metric(config, config["namespace"], "GlueControlledFailure", start)
        invocations = cloudwatch_metric(config, "AWS/Lambda", "Invocations", start,
                                        [("FunctionName", config["intake"]["name"])])
        errors = cloudwatch_metric(config, "AWS/Lambda", "Errors", start,
                                   [("FunctionName", config["intake"]["name"])])
        succeeded = cloudwatch_metric(config, "AWS/States", "ExecutionsSucceeded", start,
                                      [("StateMachineArn", config["intake"]["machine"])])
        result = {"glue_fault_log_observed": log_observed, "glue_fault_metric_sum": custom,
                  "glue_alarm_transition_observed": alarm_observed(config, names[0], start),
                  "worker_invocations": invocations, "worker_errors": errors,
                  "worker_error_alarm_transition_observed": alarm_observed(config, names[1], start),
                  "workflow_success_metric": succeeded, "dashboard_widgets": len(widgets),
                  "alarms_configured": len(alarms)}
        print("CloudWatch observation:", json.dumps(result, sort_keys=True), flush=True)
        if (log_observed and custom >= 1 and result["glue_alarm_transition_observed"] and
                invocations >= 1 and errors >= 1 and result["worker_error_alarm_transition_observed"]
                and succeeded >= 1):
            return result
        time.sleep(20)
    raise RuntimeError("CloudWatch evidence incomplete after bounded wait: "+json.dumps(result))


def verify(config, run_dir):
    # Set window before the real executions, rounded down for minute-resolution metrics.
    start = datetime.now(timezone.utc).replace(second=0, microsecond=0)-timedelta(minutes=1)
    print("Waiting 310 seconds for S3 EventBridge propagation.", flush=True)
    for seconds in (60,60,60,60,60,10):
        time.sleep(seconds)
        print("EventBridge propagation wait:", seconds, flush=True)
    a = m3.ingest(config, run_dir, "TXT-001", "Northwind Office", "3", "10.00", "30.00", "3.00",
                  "33.00", "2026-01-01", "USD", source_name="retry.txt")
    detail, _ = m2.wait_for_event(config["intake"], "incoming/retry.txt")
    states, errors = m2.history(config["intake"], detail)
    require("Extract" in states and any("TransientStageError" in str(x) for x in errors),
            "Native Step Functions retry not observed")
    baseline_count = m3.glue_run(config, run_dir, [a])
    baseline, _ = m3.analytics(config, [a])
    saved = bookmark(config)
    b = m3.ingest(config, run_dir, "TXT-002", "Delta Office Supplies", "2", "12.50", "25.00",
                  "2.50", "27.50", "2026-01-01", "USD")
    c = m3.ingest(config, run_dir, "TXT-003", "Harbor Stationery", "4", "5.00", "20.00",
                  "2.00", "22.00", "2026-01-02", "EUR")
    # Exercise the actual review queue without another model call.
    bad = run_dir/"unsupported.csv"
    bad.write_text("synthetic unsupported media")
    _, rejected = m2.case(config["intake"], "incoming/unsupported.csv", bad)
    require(rejected["status"] == "REVIEW_REQUIRED" and rejected["reason"] == "UNSUPPORTED_INPUT",
            "Unsupported input escaped review")
    messages = m2.receive_reviews(config["intake"], m2.queue_url(config["intake"], "-review.fifo"), 1)
    require(messages == [{"document_id":rejected["document_id"],"status":"REVIEW_REQUIRED",
                          "reason":"UNSUPPORTED_INPUT"}], "Unexpected review queue message")
    attempt, fault_doc = fail_glue(config, run_dir, [b,c])
    partial_key = validate_partial(baseline, curated_objects(config), [b,c], fault_doc)
    failed_bookmark = bookmark(config)
    # GetJobBookmark exposes an opaque serialized payload plus run metadata.
    # The API does not promise byte-for-byte equality after a failed attempt.
    # Record differences for diagnosis, but let the next native incremental
    # source selection prove that the effective checkpoint is still correct.
    bookmark_diagnostics = {
        "payload_changed": failed_bookmark["JobBookmark"] != saved["JobBookmark"],
        "run_id_changed": failed_bookmark.get("RunId") != saved.get("RunId"),
        "version_changed": failed_bookmark.get("Version") != saved.get("Version"),
        "attempt_changed": failed_bookmark.get("Attempt") != saved.get("Attempt"),
    }
    print("Bookmark metadata after failed run (diagnostic only):",
          json.dumps(bookmark_diagnostics, sort_keys=True), flush=True)
    partial_docs = [a] + [d for d in (b,c) if d["document_id"] == fault_doc]
    m3.analytics(config, partial_docs)
    # Crucial: no bookmark reset. The next successful incremental run must
    # re-read both new invoices and repair the partial publication.
    recovered = m3.glue_run(config, run_dir, [b,c])
    final, groups = m3.analytics(config, [a,b,c])
    require(partial_key in final and all(final[k] == v for k,v in baseline.items()),
            "Recovery changed pre-fault committed state")
    m3.verify_api(config, a)
    recovery = {"status":"PASS", "glue_input_records":[baseline_count,2,recovered],
                "bookmark_source_selection_verified":True, "bookmark_metadata_diagnostics":bookmark_diagnostics,
                "partial_publication_verified":True, "incremental_recovery_without_reset":True,
                "baseline_unchanged":True, "recovery_no_duplicates":True,
                "athena_totals":[list(x) for x in groups]}
    (run_dir/"recovery.json").write_text(json.dumps(recovery, indent=2)+"\n")
    print("M4_RECOVERY="+json.dumps(recovery, sort_keys=True), flush=True)
    monitoring = verify_monitoring(config, attempt, start)
    marker = {"status":"PASS", "mode":"LIVE_AWS_TEXT_ONLY", "textract_verified":False,
              "step_functions_retry_verified":True, "review_queue_verified":True,
              "glue_job_states":["SUCCEEDED","FAILED","SUCCEEDED"], "glue_input_records":[baseline_count,2,recovered],
              "partial_publication_verified":True, "bookmark_source_selection_verified":True,
              "bookmark_metadata_diagnostics":bookmark_diagnostics,
              "incremental_recovery_without_reset":True, "recovery_no_duplicates":True,
              "baseline_unchanged":True, "catalog_partitions":2,
              "athena_totals":[list(x) for x in groups], "iam_status_api_verified":True,
              "monitoring":monitoring}
    (run_dir/"acceptance.json").write_text(json.dumps(marker, indent=2)+"\n")
    print("M4_ACCEPTANCE="+json.dumps(marker, sort_keys=True), flush=True)


def extra_cleanup_checks(config):
    name = config["ops_name"]
    alarms = aws(config, "cloudwatch", "describe-alarms", "--alarm-names",
                 *[name+s for s in ALARM_SUFFIXES])
    dashboards = aws(config, "cloudwatch", "list-dashboards", "--dashboard-name-prefix", name)
    group = "/"+config["name"]+"/glue/output"
    filters = aws(config, "logs", "describe-log-groups", "--log-group-name-prefix", group)
    # A metric filter belongs to its log group and cannot survive group deletion.
    return {"alarms_absent":not alarms.get("MetricAlarms") and not alarms.get("CompositeAlarms"),
            "dashboard_absent":not any(d["DashboardName"] == name for d in dashboards.get("DashboardEntries", [])),
            "metric_filter_group_absent":not any(g["logGroupName"] == group for g in filters.get("logGroups", []))}


def cleanup(run_dir, config):
    m3.cleanup(run_dir, config, extra_checks=extra_cleanup_checks, marker_name="M4_CLEANUP")


def run(region, keep):
    account = preflight(region)
    run_id = secrets.token_hex(8)
    run_dir = RUNS/("m4-"+run_id)
    run_dir.mkdir(parents=True, mode=0o700)
    config = make_config(region, account, run_id)
    prepare(run_dir)
    config_path = run_dir/"config.json"
    config_path.write_text(json.dumps(config, indent=2))
    (run_dir/"m3"/"infra"/"terraform.auto.tfvars.json").write_text(json.dumps(
        {"aws_region":region, "account_id":account, "run_id":run_id}))
    print("M4 run ID:", run_id, "\nLocal state:", run_dir, flush=True)
    for args in (("init","-input=false"),("validate",),("plan","-input=false","-out=m4.tfplan")):
        m1.tf(run_dir/"m3", *args)
    print("Review plan: full M2/M3 stack plus CloudWatch dashboard, three metric alarms and log filter. "
          "Three bounded Glue runs including one intentional failure. Charges or credits may apply. "
          "No SNS actions, schedules or persistent compute. Teardown automatically follows unless --keep.", flush=True)
    if input("Type APPLY to authorize test and scoped cleanup: ").strip() != "APPLY":
        print("No apply performed.")
        return
    require(m1.identity(region)==account, "Account changed since plan")
    try:
        m1.tf(run_dir/"m3", "apply", "-input=false", "m4.tfplan")
        config["api_endpoint"] = json.loads(m1.tf(run_dir/"m3","output","-json",capture=True).stdout)["api_endpoint"]["value"]
        config_path.write_text(json.dumps(config, indent=2))
        print("CloudWatch dashboard:", "https://"+region+".console.aws.amazon.com/cloudwatch/home?region="+region+"#dashboards:name="+config["ops_name"], flush=True)
        verify(config, run_dir)
    finally:
        resume = f"python3 platform_v03/scripts/m4.py cleanup {run_id}"
        if keep:
            print("Stack retained:", resume, flush=True)
        else:
            try:
                cleanup(run_dir, config)
            except BaseException:
                print("Cleanup incomplete; retain state. Retry:", resume, file=sys.stderr)
                raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["preflight","run","cleanup"])
    parser.add_argument("run_id", nargs="?")
    parser.add_argument("--region", default=os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION") or "us-east-1")
    parser.add_argument("--keep", action="store_true")
    args = parser.parse_args()
    if args.action == "preflight":
        preflight(args.region)
    elif args.action == "run":
        require(args.run_id is None, "Run ID generated automatically")
        run(args.region, args.keep)
    else:
        require(args.run_id and re.fullmatch("[a-f0-9]{16}",args.run_id), "Specify exact run ID")
        run_dir = RUNS/("m4-"+args.run_id)
        config = json.loads((run_dir/"config.json").read_text())
        expected = make_config(config["region"], config["account_id"], args.run_id)
        require(config == {**expected, **({"api_endpoint":config["api_endpoint"]} if "api_endpoint" in config else {})},
                "Run configuration mismatch")
        print("Destroy only", config["ops_name"], config["name"], config["intake"]["name"], config["region"])
        if input("Type DESTROY: ").strip()=="DESTROY":
            cleanup(run_dir, config)


if __name__ == "__main__":
    main()
