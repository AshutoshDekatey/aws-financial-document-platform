# M3 — From validated invoices to a queryable financial data product

**Status: live AWS text-only acceptance and cleanup passed.** See [owner evidence](../evidence/m3.md).
M2 has already passed live in text-only mode. M3 reuses that real workflow;
it does not generate mock validated JSON or simulate Glue/Athena. Textract
stays disabled on this account, and images remain routed to review.

## What this proves

Think of an invoice as a receipt. The first two milestones put it into a
filing cabinet (S3), automatically extract its printed fields (Step Functions,
Lambda and Bedrock), check the math and record its status (DynamoDB).

M3 makes that data useful to a finance team:

- **Glue** runs actual PySpark in a managed AWS ETL job. It reads the accepted
  JSON files, checks their contract, and creates explicitly typed Parquet
  invoice headers. Each accepted invoice keeps its stable SHA-256 ID.
- **Glue job bookmarks** remember which S3 objects a successful run processed.
  A new invoice should not cause all older files to be rewritten.
- **Partitioning** places Parquet under invoice date and currency folders.
  Glue Data Catalog registers the table and the exact partitions.
- **Athena** reads that Parquet directly in S3, using SQL. It aggregates
  integer minor units only within the same currency, avoiding floating-point
  rounding and invalid cross-currency totals.
- **API Gateway** provides a read-only IAM-authenticated HTTP status endpoint.
  Lambda reads only the DynamoDB entry for the requested document; the
  response excludes internal ownership fields and raw invoice contents.
- **Terraform** creates and deletes the entire isolated stack with a
  single local state file. No separately retained M2 stack is required.

```mermaid
flowchart LR
    A[Text invoices in S3] --> B[EventBridge]
    B --> C[Step Functions]
    C --> D[Lambda and Bedrock]
    D --> E[Validation]
    E --> F[S3 validated JSON]
    E --> G[DynamoDB status]
    E --> H[SQS review]
    F --> I[Glue PySpark and bookmarks]
    I --> J[Partitioned Parquet on S3]
    I --> K[Glue catalog]
    J --> L[Athena SQL]
    K --> L
    G --> M[Status Lambda]
    M --> N[IAM HTTP API]
```

### Why not just append to Parquet?

A bookmark tracks the source, not an end-to-end transaction across S3 and
Glue Catalog. If a job fails after writing some data, the bookmark may not
advance. If the bookmark is reset, all source files can be read again.
Appending on replay would double-count invoices.

Instead the job writes an isolated Spark staging directory, checks there is
exactly one Parquet part, and publishes it to the same deterministic object
key on every replay. It then registers (or verifies) the partition. The source
bookmark advances only after all these operations succeed. A failure may leave
a subset of documents published or staging files; retrying repairs that
state without creating duplicate published keys. This is **per-document
idempotency**, not an atomic multi-invoice transaction.

This demo is intentionally bounded to 100 input documents per Glue run and
one Parquet object per invoice. That makes replay behavior straightforward to
observe. A larger production lake would use larger files, compaction, and a
transactional table format rather than driver collection and tiny Spark writes.
The curated table contains invoice headers; line items remain in validated JSON.

## Owner test (WSL)

From the repository root on the `cloud-native-data-ai-v0.3` branch:

```bash
git pull --ff-only origin cloud-native-data-ai-v0.3
python3 -m unittest discover -s platform_v03/tests -v
python3 platform_v03/scripts/m3.py preflight --region us-east-1
python3 platform_v03/scripts/m3.py run --region us-east-1
```

Preflight verifies the current credential/account, regional Bedrock and ASL,
and read access to the Glue, Athena and API Gateway control planes. It does
not prove entitlement to run Glue, submit Athena queries, or create resources.
Use the same authorized short-lived AWS login/profile as M2. Do not create
root access keys or upgrade your AWS plan just to complete this portfolio.

The runner first validates and shows a Terraform plan. Type `APPLY` only
when the account, region, permissions, resources and billing implications are
acceptable. The runner waits 310 seconds for S3 EventBridge propagation;
expect multiple minutes per Glue run. Three Glue 5.0 jobs use two G.1X workers
with a 10-minute timeout each, no automatic retry, and one concurrent run.
Athena workgroup per-query scan cutoff is 10 MiB, so queries stay small.
These controls reduce exposure, but do not guarantee a specific amount billed.
Check your account's AWS credit/plan and [Glue pricing](https://aws.amazon.com/glue/pricing/),
[Athena pricing](https://aws.amazon.com/athena/pricing/) before applying.

| Test | Required result |
|---|---|
| Upload first two text invoices | Two actual native M2 executions accepted |
| Run Glue | 2 new input records, 2 stable Parquet keys |
| Query Athena | USD: 2 invoices, subtotal 5500, tax 550, total 6050 minor units |
| Upload third text invoice | Actual M2 execution accepted |
| Run Glue again | 1 new input record; initial files' ETags unchanged |
| Query Athena | Existing USD result plus EUR: 1 invoice, subtotal 2000, tax 200, total 2200 |
| Reset Glue bookmark and run | 3 input records; same exact three canonical keys and two partition groups |
| Verify API | Signed GET returns ACCEPTED; unsigned denied, unknown ID 404, malformed ID 400 |
| Clean up | Empty state and exact sandbox resource absence |

The acceptance runner prints the Glue job state, actual Athena results, and
`M3_ACCEPTANCE=` only when all checks pass. **It will not label a local fake
as live AWS acceptance.** The API request uses the CLI credential provider
in-memory for SigV4 signing; no keys are stored or printed.

By default the runner stops active sandbox work and runs Terraform destroy,
then audits the exact resource names. It prints `M3_CLEANUP=` on audit.
Report both markers. If failure occurs, share the redacted first error
and cleanup marker; never share credentials, state files, or signing headers.

If cleanup is interrupted, keep the printed run directory and run:

```bash
python3 platform_v03/scripts/m3.py cleanup YOUR_RUN_ID
```

The cleanup command requires the original account and exact run ID, then a
DESTROY confirmation. `--keep` is optional for inspection and disables
automatic teardown; do not use it for a normal acceptance run.

## File guide

- `infra/main.tf`: M2 module, Glue job/catalog, Athena workgroup, API Lambda,
  IAM policies, log groups, HTTP API; `infra/versions.tf`: provider configuration.
- `infra/etl.py`: native Glue job script containing Spark projection,
  Parquet writing, stable publishing, partition registration and bookmark commit.
- `infra/lambda/status.py`: read-only DynamoDB status handler.
- `../scripts/m3.py`: preflight, plan/apply, live integration verification,
  IAM signing and scoped cleanup.
- `../tests/test_m3.py`: offline data contracts, mocked replay/partition
  behavior, API and run-scope checks. These tests do not run AWS Glue.

AWS service references:
[Glue job bookmarks](https://docs.aws.amazon.com/glue/latest/dg/monitor-continuations.html),
[Glue Spark bookmark programming](https://docs.aws.amazon.com/glue/latest/dg/programming-etl-connect-bookmarks.html),
[IAM authorization for HTTP APIs](https://docs.aws.amazon.com/apigateway/latest/developerguide/http-api-access-control-iam.html).
