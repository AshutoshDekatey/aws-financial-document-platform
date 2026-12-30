# M4 — Operational reliability, CloudWatch and delivery checks

**Status: live AWS text-only recovery, acceptance and cleanup passed (2026-12-31).**
All four planned milestones have now passed within the verified text-only scope.
The corrected GitHub Actions checks also passed. See [M4 owner evidence](../evidence/m4.md) and [project ELI5 guide](../ELI5.md). No OCR claim is made.

## Mental model (ELI5)

A truck delivers two new invoices to the warehouse. The warehouse worker
(Glue) stores the first box but then crashes before recording that delivery
is complete (its job bookmark). If the truck returns with both boxes,
the warehouse must not count the first box twice.

The test repeats exactly that scenario using real M2-validated JSON, real
Glue, real S3 Parquet, real Glue Catalog and Athena. It intentionally fails
**after the first new canonical file and its partition are published and
before bookmark commit**. The next Glue invocation, without a bookmark reset,
must see both incoming records, overwrite the stable key for the first, and
publish the second. Athena verifies the repaired dataset, not just a green job.

CloudWatch collects the failure message from the Glue output log. A log
metric filter turns the message into a number, an alarm detects that number,
and a dashboard shows the metric alongside native AWS signals. It is not a
fake metric written from the test runner.

```mermaid
flowchart LR
  A[Real text invoices] --> B[Step Functions and Bedrock]
  B --> C[S3 validated JSON]
  C --> D[Glue Spark ETL]
  D --> E[One canonical Parquet key per invoice]
  D --> F[Native job bookmark]
  E --> G[Athena reconciliation]
  D --> H[CloudWatch log]
  H --> I[Log metric filter]
  I --> J[CloudWatch alarm]
  J --> K[Dashboard]
  L[GitHub Actions] --> M[Python tests and Terraform validate]
  M --> N[Owner-reviewed WSL plan and apply]
```

## Test sequence

| Scenario | Acceptance |
|---|---|
| Live text invoice with controlled transient error | Step Functions history shows the retry; accepted document and real Lambda error |
| Baseline Glue run | 1 new accepted invoice; one stable Parquet key |
| Two additional valid text invoices and an unsupported CSV | 2 accepted; CSV routed to one actual SQS review message |
| Controlled Glue failure | FAILED job; fault journal after one new canonical publication; no success journal |
| Inspect partial state | Exactly 2 canonical keys (1 baseline + 1 new); Athena matches those two docs; old ETag unchanged; bookmark metadata logged for diagnosis |
| Retry normal Glue run | exactly the 2 new document IDs without bookmark reset, exactly 3 curated objects; baseline ETag unchanged |
| Athena | USD 2 invoices: subtotal 5500, tax 550, total 6050; EUR 1 invoice: subtotal 2000, tax 200, total 2200 |
| Status API | Signed, unsigned, unknown and invalid requests as in M3 |
| CloudWatch | Actual Glue log, custom metric >=1, real Glue alarm transition, native Lambda invocations/errors and Lambda alarm transition, Step Functions success datapoints; five-widget dashboard |
| Cleanup | M3's 13 checks plus scoped alarms, dashboard and metric-filter log group absent |

The initial live attempt reached the intentional failure and recorded a
partial publication, but an overly strict verifier assumed the opaque
`GetJobBookmark` payload and run ID were invariant after a failed attempt.
A change to either does not prove the effective source checkpoint advanced.
The corrected test records these differences only as diagnostics; it requires
the next native job (without any bookmark reset) to read exactly both new
document IDs, not the baseline invoice. If the effective checkpoint really
advanced incorrectly, that source audit still fails. Historical metadata is
not exposed in the markers, only change flags. The successful rerun confirmed
that the serialized payload stayed unchanged while run ID, version and attempt
changed. The next real Glue run correctly re-read the two new invoices; this
proves effective source selection, not byte-level metadata invariance.

The workflow-failed alarm is configured, not intentionally fired. The
controlled Glue failure demonstrates one specific post-publish boundary; this
is not an exhaustive distributed fault-tolerance test, and a partially
published dataset can be visible until repaired. The other two alarms watch
native Lambda errors and failed Step Functions executions. No SNS actions are
configured; alarm state transitions are checked from actual history. The review
queue backlog and workflow failures are dashboard signals; the queue message
itself is verified independently, not inferred from a metric.

### Delivery pipeline

[GitHub Actions](../../.github/workflows/platform-v03.yml) runs the offline
Python suite and Terraform init/validate for M1/M2/M3 and the assembled M4
root. It does not configure AWS credentials, run a plan against a real
account or apply any changes. The existing legacy SAM CI remains unchanged.
Delivery uses an owner-run revision, an explicit Terraform plan,
APPLY approval, live acceptance and teardown. Automated CI plus gated manual
deployment is intentional; fully automated production CD is not implemented.

## Owner-run test

From the repository root on the `cloud-native-data-ai-v0.3` branch:

```bash
git pull --ff-only origin cloud-native-data-ai-v0.3
python3 -m unittest discover -s platform_v03/tests -v
python3 platform_v03/scripts/m4.py preflight --region us-east-1
python3 platform_v03/scripts/m4.py run --region us-east-1
```

Review the plan before typing APPLY. The runner copies the proven M2/M3
Terraform into a fresh local run directory and adds the M4 monitoring
overlay. Resource prefixes `adp-m2-`, `adp-m3-`, `adp-m4-` all share
the same random run ID; no prior resources are reused. This test uses
three Glue 5.0 runs with 2 G.1X workers, at most 10 minutes each and no
automatic Glue retry. The second run **must fail**; the third must recover.
The runner may wait up to eight additional minutes for CloudWatch log,
metric and alarm history propagation. The dashboard URL is printed; view it
while the test runs, before teardown. There are no SNS notifications or
scheduled invocations.

Check account service entitlements and pricing before applying:
[Glue](https://aws.amazon.com/glue/pricing/),
[Athena](https://aws.amazon.com/athena/pricing/),
[CloudWatch](https://aws.amazon.com/cloudwatch/pricing/).
Costs/credits may apply, including a custom metric and dashboard; time limits
are not a guaranteed budget cap. Do not upgrade your AWS plan merely to
complete the exercise. If AWS rejects CloudWatch permissions or the plan,
report the first redacted error rather than weakening the IAM controls.

The runner now emits `M4_RECOVERY=` after the actual recovery, reconciliation and API checks, before monitoring. It is partial evidence only. Success requires both `M4_ACCEPTANCE=` and `M4_CLEANUP=`. The default
teardown stops scoped jobs and workflows, destroys all sandbox infrastructure,
and audits exact resource names. If interrupted:

```bash
python3 platform_v03/scripts/m4.py cleanup YOUR_RUN_ID
```

Use the original account, exact printed run ID, and confirm DESTROY. Keep
the run directory until cleanup passes. CloudWatch may retain historical
metric datapoints and alarm history according to service retention; these are
not active alarms, dashboards or ongoing metric producers. Do not claim that
historical telemetry has been erased.

### Files

- `infra/observability.tf` — dashboard, three alarms, log metric filter.
- `../m3/infra/etl.py` — optional, sandbox-guarded fault injection; disabled by default.
- `../scripts/m4.py` — actual AWS acceptance, telemetry polling and cleanup.
- `../tests/test_m4.py` — offline fault journal, partial-data contracts,
  monitoring parsing, exact scope, no-apply and failed-apply cleanup checks.
- `../../.github/workflows/platform-v03.yml` — credential-free CI.

References: [Glue job bookmarks](https://docs.aws.amazon.com/glue/latest/dg/monitor-continuations.html),
[CloudWatch log metric filters](https://docs.aws.amazon.com/AmazonCloudWatch/latest/logs/MonitoringLogData.html),
[CloudWatch alarm history](https://docs.aws.amazon.com/AmazonCloudWatch/latest/APIReference/API_DescribeAlarmHistory.html).
