# AWS Cloud-Native Data & AI Platform — ELI5 engineering guide

**Status:** all four planned milestones passed real AWS acceptance and
teardown in us-east-1, within the text-only scope (2026-12-31). M5 separately passed the live Bedrock extraction benchmark (8/8 synthetic cases).
[Final evidence](evidence/m4.md) · [Runbook](README.md) ·
[Operational acceptance](m4/README.md)

This is a synthetic financial document pipeline built to learn how data
engineering, applied AI, cloud engineering, APIs and operations fit together.
It is not a real bank or payment system. The older SAM implementations are
kept separate; this guide describes Terraform v0.3.

## 1. What problem does this solve?

Imagine a finance department receives thousands of invoices. A person would
normally open each invoice, type its details into a spreadsheet, check the
amounts, mark questionable invoices, and prepare a report.

This platform automates that *information-processing* flow. It accepts
synthetic files, extracts printed fields with an LLM, verifies the structure
and checks the numbers, saves accepted JSON, transforms those records into
a queryable Parquet dataset, provides a status API, and collects monitoring
signals. It never approves, pays or modifies a real invoice.

Four important engineering questions:

1. Can we turn a new file into a structured record automatically?
2. Can we stop duplicate uploads and invalid amounts from polluting reporting?
3. Can we efficiently process new data and recover after an interrupted job?
4. Can we see what happened and provision or tear down the infrastructure safely?

## 2. Everything at a glance

```mermaid
flowchart TD
  IN[New synthetic text invoice] --> S3[S3 incoming]
  S3 --> EB[EventBridge event]
  EB --> SF[Standard Step Functions]
  EB -. delivery error .-> DLQ[SQS delivery DLQ]
  SF --> CL[Lambda claim]
  CL --> DB[DynamoDB status and ownership]
  CL --> N[Lambda normalize]
  N -. image OCR not live verified .-> OCR[Optional Textract]
  N --> LLM[Bedrock Nova Micro]
  LLM --> VAL[Python schema and Decimal checks]
  VAL --> |accepted| JSON[S3 validated JSON]
  VAL --> |review required| REVIEW[SQS review]
  N --> |unsupported or disabled OCR| REVIEW
  JSON --> DB
  REVIEW --> DB
  JSON --> GLUE[Glue 5.0 PySpark]
  GLUE --> BKM[Job bookmark]
  GLUE --> PQ[Stable Parquet objects]
  GLUE --> CAT[Glue Data Catalog]
  PQ --> ATH[Athena SQL]
  CAT --> ATH
  DB --> API[Status Lambda]
  API --> HTTP[IAM-authenticated API Gateway]
  SF --> MON[CloudWatch]
  CL --> MON
  GLUE --> MON
  MON --> AL[Alarm and dashboard]
  GH[GitHub Actions] --> TEST[Python and Terraform checks]
  TEST --> TF[Owner-approved Terraform deployment]
```

| Technology | ELI5 role | Where to find its implementation |
|---|---|---|
| AWS S3 | A filing cabinet for originals, work files, validated JSON and Parquet | [Terraform M2](m2/infra/main.tf), [ETL](m3/infra/etl.py) |
| IAM | A permission card limiting which services can read or modify resources | [M2 IAM](m2/infra/main.tf), [M3 IAM](m3/infra/main.tf) |
| Terraform | Blueprint and inventory for creating and removing the cabinet, machines and access cards | [M3 root](m3/infra/main.tf), [M4 overlay](m4/infra/observability.tf) |
| EventBridge | Notification bell when a file arrives | [M2 event rule](m2/infra/main.tf) |
| Step Functions | Supervisor following a workflow diagram, including retries and failure routes | [ASL definition](m2/infra/workflow.asl.json) |
| Lambda | Short-lived workers performing specific tasks | [Worker](m2/infra/lambda/worker.py) |
| DynamoDB | A fast status and ownership register indexed by a document fingerprint | [M2 worker](m2/infra/lambda/worker.py) |
| Bedrock / Nova Micro | An AI reader converts printed text into candidate JSON | [Extraction](m2/infra/lambda/worker.py) |
| Python / Decimal | The checker of data types, printed labels and financial arithmetic | [Validation](m2/infra/lambda/finance.py) |
| SQS | A tray for items that need attention and a separate tray for undelivered events | [M2 queues](m2/infra/main.tf) |
| Glue / PySpark | Managed transformation workers read validated JSON and write typed Parquet | [ETL script](m3/infra/etl.py) |
| Glue bookmark | The remembered source-processing checkpoint | [ETL and runner](m3/infra/etl.py) |
| Glue Data Catalog | A directory of table schemas and partition locations | [M3 Terraform](m3/infra/main.tf) |
| Athena | Answers SQL queries by reading the files in S3 | [M3 acceptance](scripts/m3.py) |
| API Gateway | A secure service entrance for querying document status | [Status handler](m3/infra/lambda/status.py) |
| CloudWatch | Logs, metrics, alarms and dashboard for what is happening | [M4 overlay](m4/infra/observability.tf) |
| GitHub Actions | Automatically checks the code and infrastructure blueprint | [CI workflow](../.github/workflows/platform-v03.yml) |
| Textract | Optional OCR worker for raster images; implemented but not live verified | [M2 scope](m2/README.md) |

## 3. M1 — Build the smallest real cloud system

Terraform creates private, encrypted S3 storage, a scoped IAM execution role,
a Lambda function and logs. The owner uploads a synthetic document and invokes
Lambda directly. The function validates the file key and bytes and calculates
a SHA-256 content fingerprint. It writes a receipt at a deterministic key.

A second file containing the same bytes produces the same ID. An atomic S3
conditional create prevents a second receipt from replacing the original.
This is content deduplication, not detection of two different invoices that
happen to refer to the same real-world obligation.

**Why Terraform?** You describe resources in version-controlled HCL rather than
clicking through the console every time. Terraform compares that description to
state and creates a plan. The provider requests infrastructure changes from AWS.
State links the declaration to real resources. Destroy uses the same scope to
remove those resources. Never commit state or credentials.

M1 live evidence: five Lambda invocations, one receipt, immutable replay,
invalid/empty input rejection, eight resources destroyed.

[Evidence](evidence/m1.md) · [M1 implementation](infra/main.tf)

## 4. M2 — Turn a text invoice into data

### Follow one file

A synthetic text invoice can look like this:

```text
SYNTHETIC INVOICE
Vendor: Northwind Office
Invoice number: TXT-001
Invoice date: 2026-01-01
Currency: USD
Description: Office paper
Quantity: 3
Unit price: 10.00
Line amount: 30.00
Subtotal: 30.00
Tax: 3.00
Total: 33.00
```

The owner creates the input object under `incoming/` in the run-specific
bucket. The S3 policy requires conditional writes. The EventBridge rule matches
the bucket and incoming prefix and launches a real Standard Step Functions
execution. An EventBridge delivery DLQ is separately configured, rather than
confusing delivery failures with business rejections.

The workflow calls the Lambda worker with a sequence of operations:

| State/task | What happens |
|---|---|
| Claim | Read the exact notified object using its ETag, check basic bounds, compute content hash, conditionally claim ownership in DynamoDB |
| Normalize | Decode bounded UTF-8 text, or optionally OCR a supported raster image in the full mode |
| Extract | Send normalized text to the regional Bedrock Nova Micro model; store candidate and token usage |
| Validate | Check strict schema, printed labels and financial arithmetic; save accepted JSON |
| Review | Send a deterministic review request to the FIFO SQS queue and record review required |
| Operational failure | Record error and route review where applicable; failed execution remains distinct from business review |

DynamoDB prevents two concurrent workflow owners from claiming the same
supported content. A normal duplicate returns a terminal duplicate status or
an in-flight status rather than entering the model stage. The source is pinned
by its ETag; unexpected changes fail closed. Work artifacts are stored under a
deterministic document path and may be reused on retries.

A simplified *illustration* of the accepted JSON:

```json
{
  "vendor": "Northwind Office",
  "invoice_number": "TXT-001",
  "invoice_date": "2026-01-01",
  "currency": "USD",
  "subtotal_minor": 3000,
  "tax_minor": 300,
  "total_minor": 3300,
  "ocr_used": false,
  "model_id": "amazon.nova-micro-v1:0"
}
```

The real record also includes a stable document ID, source key, ETag,
schema version and line items. The exact contract is defined in
[finance.py](m2/infra/lambda/finance.py) and [worker.py](m2/infra/lambda/worker.py).

### Why separate AI and validation?

The AI can read text and propose fields, but it can also hallucinate or
incorrectly repair a printed number. The prompt explicitly requests exact
printed values and treats the source as untrusted content. The Python
validator uses deterministic rules, compares available explicitly labeled
monetary fields, and checks line amounts and totals using Decimal rather than
binary floating point. Monetary amounts stored for analytics are integers in
minor units: USD 33.00 is 3300 cents.

If required fields are missing or inconsistent, send the item to review rather
than inventing a valid record. The review queue is a place for downstream
human processing; no human-review UI or payment approval was implemented.

### Retries and idempotency

A synthetic pre-inference error on `incoming/retry.txt` deliberately causes
one real Lambda failure. Step Functions records the failure and retries the
task. The next invocation extracts the text successfully. Retries are bounded.

If a model invocation returns but the worker fails before storing its artifact,
a retry may invoke the model again. The platform does not claim exactly-once
external inference. It performs content claims and uses deterministic artifacts
to make ordinary replays safe. Automatic recovery of abandoned processing
claims is outside this project's verified scope.

### What about Textract?

The optional full mode can use Textract to convert raster-image text before
Bedrock extraction. The live account returned a subscription/entitlement error.
We explicitly disabled OCR for live acceptance instead of pretending that the
LLM performed equivalent OCR. Images were routed to review; the second accepted
document was actual plain text. Native Textract is implemented but unverified.

M2 live text scope: six native event cases, a manual replay, two accepted
documents, three reviews, three live Bedrock usage records, checked duplicate
executions and successful destruction of 21 resources. The delivery DLQ was
configured and checked empty; no forced delivery-failure replay was performed.

[Runbook](m2/README.md) · [Text-only evidence](evidence/m2-text-only.md)

## 5. M3 — Data engineering, not another AI call

### Why convert JSON to Parquet?

JSON is convenient for representing one invoice and keeping its original fields.
An analytics query, however, might need only date, currency and total from many
invoices. Parquet stores columns in a typed, column-oriented format, making it
possible for an engine to read just relevant columns rather than parse every
JSON field. The demo uses small per-invoice files for clarity, not for optimal
large-scale performance.

The real Glue Spark job reads only the validated prefix using a DynamicFrame
with a stable transformation context. PySpark converts data to explicitly
typed columns; the contract check verifies IDs and monetary arithmetic.
Line items stay in the validated JSON; the curated table contains invoice
headers and a line count.

### How do partitions and catalogs work?

S3 is object storage, not a SQL database. The file keys use a convention:

```text
incoming/TXT-001.txt
work/<document_id>/text.json
work/<document_id>/candidate.json
validated/<document_id>.json
staging/<attempt>/<temporary-directory>/part-....parquet
curated/invoice_date=2026-01-01/currency=USD/<document_id>.parquet
audit/<attempt>.json
```

The Glue Catalog describes the header columns and registers each date/currency
partition. It tells Athena which Parquet paths correspond to the SQL table.
There is no separately provisioned database server running Athena queries.
The actual Glue job registers or verifies partitions and publishes stable keys.

An example of the real aggregation pattern:

```sql
SELECT invoice_date,
       currency,
       COUNT(*) AS invoice_count,
       SUM(subtotal_minor) AS subtotal_minor,
       SUM(tax_minor) AS tax_minor,
       SUM(total_minor) AS total_minor
FROM financial_documents
GROUP BY invoice_date, currency
ORDER BY invoice_date, currency;
```

| Invoice date | Currency | Count | Subtotal (minor) | Tax (minor) | Total (minor) |
|---|---|---:|---:|---:|---:|
| 2026-01-01 | USD | 2 | 5500 | 550 | 6050 |
| 2026-01-02 | EUR | 1 | 2000 | 200 | 2200 |

Currency grouping is deliberate. Summing USD cents and EUR cents into one
total without converting currencies would be financially misleading.

### Incremental processing vs replay

The Glue bookmark records source progress. M3 demonstrates it with real AWS
runs:

| Run | New source documents read | Result |
|---|---:|---|
| Initial | 2 | Two canonical keys |
| Incremental | 1 | Third key; first two ETags unchanged |
| Full replay after bookmark reset | 3 | Exactly the same three canonical keys and Athena totals |

A bookmark alone is not an exactly-once sink guarantee. We use a stable key per
document, so re-reading a document replaces that same complete object rather
than appending a second invoice. The job writes to isolated staging and requires
one Parquet part, copies it to the canonical key, registers the partition, then
commits the bookmark after the work succeeds.

### Status API: how does another system query processing state?

The HTTP API exposes a read-only route:

```text
GET /documents/<64-lowercase-hex-document-id>
```

The caller signs the request with AWS SigV4; API Gateway enforces IAM
authorization. Its Lambda retrieves just the DynamoDB row and returns allowlisted
status fields. A missing ID returns 404; a malformed ID returns 400; unsigned
requests are denied. Responses avoid internal ownership fields and raw invoice
contents. This is not a customer-facing multi-tenant application.

[Runbook](m3/README.md) · [Live M3 evidence](evidence/m3.md)

## 6. M4 — Prove the system can recover

A normal success is useful but incomplete. If publishing two new records
fails halfway, a rerun needs to repair the dataset without doubling amounts.

This is the actual M4 drill:

| Phase | Native Glue outcome | Input count | Canonical invoice count |
|---|---|---:|---:|
| Baseline | SUCCEEDED | 1 | 1 |
| Fault | FAILED (intentional) | 2 | 2: baseline + one new |
| Recovery | SUCCEEDED | 2 | 3 |

A test-only, sandbox-scoped flag injects the fault after the first new
publication and partition registration, and before `job.commit()`. The fault
journal records the exact partial publication. There is no success journal
for this failed job. Athena verifies the visible partial state.

The next ordinary incremental job re-reads the two new IDs. It overwrites the
deterministic key of the partly published record and creates the other key. The
original baseline ETag stays unchanged. There is **no bookmark reset** in M4.
Athena verifies the exact row-level data and finance totals after recovery.

One practical debugging lesson: the initial verifier incorrectly demanded
that the entire returned Glue bookmark and run ID stay identical after a
failure. The corrected live test recorded metadata flags and checked actual
source selection. The serialized payload stayed unchanged, while run ID,
attempt and version changed. The recovery still read exactly the two intended
records. That is stronger behavioral evidence than comparing opaque metadata.

This is per-document idempotency, not an atomic transaction across the entire
batch. The partially published state is visible until the retry repairs it.

### How does CloudWatch fit?

| Signal | Meaning in the verified run |
|---|---|
| Lambda Invocations | 15 actual worker invocations |
| Lambda Errors | 1 actual controlled transient failure |
| Step Functions ExecutionsSucceeded | 4 terminal successful workflows, including a business-review route |
| Glue output log | Contains the test's actual failure marker |
| GlueControlledFailure metric | CloudWatch Logs metric filter emitted a count of 1 |
| Glue and Lambda error alarms | Both real transitions to ALARM were observed |
| Workflow-failure alarm | Configured, not intentionally triggered |
| Dashboard | Four metric widgets and one alarm widget |

The metric is derived from the actual log, not fabricated by posting a test
metric. CloudWatch accumulation and alarm evaluation are asynchronous, so the
runner polls for bounded evidence. Alarm actions are disabled; there are no
SNS email notifications. The dashboard and alarms are removed by cleanup.

[Live evidence](evidence/m4.md) · [M4 runbook](m4/README.md)

## 7. How deployment and testing fit together

```mermaid
flowchart LR
  G[Git commit] --> CI[GitHub Actions]
  CI --> UT[Python offline tests]
  CI --> TV[Terraform init and validate]
  UT --> PLAN[Owner reviews Terraform plan]
  TV --> PLAN
  PLAN --> APPLY[Explicit APPLY]
  APPLY --> LIVE[Real services and acceptance]
  LIVE --> DESTROY[Terraform destroy]
  DESTROY --> AUDIT[Exact-scope cleanup audit]
```

The GitHub Actions job checks the 68 Python offline tests and validates the
Terraform roots without AWS credentials. It does not deploy to AWS. The
actual integration tests run in the owner's AWS account, initiated from WSL.
That is automated CI plus an explicit deployment gate, not fully automated
production continuous deployment.

Each run creates a private local folder and independent Terraform state, using
a random run ID. M4 reuses the tested M2/M3 Terraform implementation and adds
a monitoring overlay. The service resources have the same run ID across the
M2/M3/M4 prefixes. They are not reused from an older stack.

The test runner requires the owner to inspect the plan and type APPLY. On
success or a failure, the default path attempts service shutdown, Terraform
destroy and scoped cleanup verification. It checks identity before teardown
and does not delete unrelated AWS resources. An interrupted run may need the
exact run ID and original identity to finish cleanup.

### Commands (not necessary to run again just to view the project)

Prerequisites: authorized AWS CLI v2 credentials, Python 3.12 and Terraform 1.6+
on WSL or Linux. See [platform setup](README.md).

```bash
git switch cloud-native-data-ai-v0.3
git pull --ff-only origin cloud-native-data-ai-v0.3
python3 -m unittest discover -s platform_v03/tests -v
python3 platform_v03/scripts/m4.py preflight --region us-east-1
python3 platform_v03/scripts/m4.py run --region us-east-1
```

Preflight is not a proof of all create permissions or entitlements. The native
run provisions real services and may consume credits or incur costs. Check
prices and limits; do not upgrade an AWS plan merely for this demo. The
runner waits for S3 EventBridge propagation and runs three bounded Glue Spark
jobs (2 G.1X workers, each at most 10 minutes, no automatic Glue retries).
The Athena scan cutoff is 10 MiB per query. These are exposure controls, not
a billing cap.

For M4, look for `M4_RECOVERY`, `M4_ACCEPTANCE` and `M4_CLEANUP`.
Only the acceptance and cleanup PASS together establish the full gate.
To recover interrupted teardown from the repository root:

```bash
python3 platform_v03/scripts/m4.py cleanup YOUR_RUN_ID
```

Use the **exact** run ID, original AWS account and a DESTROY confirmation.
Do not delete local state until verified. Do not share state files, raw
credentials, personal invoices, account IDs or signing headers.

## 8. Where to read the code

| File | Why read it |
|---|---|
| [infra/main.tf](infra/main.tf) | Smallest infrastructure sandbox |
| [m2/infra/main.tf](m2/infra/main.tf) | Storage, IAM, queue, DynamoDB, state machine, event routing |
| [workflow.asl.json](m2/infra/workflow.asl.json) | States, transitions, retries and catches |
| [worker.py](m2/infra/lambda/worker.py) | AWS SDK operations, claiming, extraction and review |
| [finance.py](m2/infra/lambda/finance.py) | Deterministic financial checks |
| [m3/infra/main.tf](m3/infra/main.tf) | Glue job, catalog, Athena and HTTP API |
| [etl.py](m3/infra/etl.py) | Spark types, bookmark, publish, partitions and fault injection |
| [status.py](m3/infra/lambda/status.py) | Read-only DynamoDB status handler |
| [m4/infra/observability.tf](m4/infra/observability.tf) | Log metric filter, dashboard and alarms |
| [scripts/m4.py](scripts/m4.py) | End-to-end AWS acceptance, monitoring and teardown |
| [tests/](tests/) | Mocked offline contracts, replay, scope and safety tests |
| [CI workflow](../.github/workflows/platform-v03.yml) | Credential-free automated checks |

## 9. Evidence and limitations

| Milestone | Status | Evidence |
|---|---|---|
| M1 — infrastructure and intake | PASS | [M1](evidence/m1.md) |
| M2 — event-driven AI extraction | PASS, text-only | [M2](evidence/m2-text-only.md) |
| M3 — incremental data engineering and API | PASS, text-only | [M3](evidence/m3.md) |
| M4 — operational recovery and monitoring | PASS, text-only | [M4](evidence/m4.md) |

M4 teardown destroyed 44 resources and passed all 16 exact-scope checks.
The final tested revision passed both [engineering CI](https://github.com/AshutoshDekatey/aws-intelligent-document-pipeline/actions/runs/52808415761)
and [legacy SAM CI](https://github.com/AshutoshDekatey/aws-intelligent-document-pipeline/actions/runs/52808415856).
Historical telemetry may remain for the service's retention period.

What was **not** demonstrated:

- Native OCR in Textract, due account entitlement. Images are routed to review.
- Large-scale throughput, load testing or production readiness.
- Full invoice approval/payment, PDF extraction, arbitrary document formats,
  multi-tenant authorization, or business-level duplicate detection.
- Exactly-once external Bedrock inference, globally atomic batch publication,
  abandoned-claim lease recovery or a forced EventBridge DLQ replay drill.
- Continuous production deployment, notification escalation, automated
  Glue retry scheduling or a guaranteed maximum bill.
- The Glue sandbox caps 100 records per job and collects them on the driver;
  one tiny Parquet file per invoice simplifies stable-key verification but
  is not an efficient large-scale layout. A production design would need
  larger files, compaction, and a transactional table format or staged
  commit protocol.

The strongest claim is not “used many AWS services.” It is that a verified
pipeline took real text through native AWS events, LLM extraction and
deterministic validation into an incremental queryable dataset, recovered
from an actual interrupted Spark job, reconciled the result and emitted
observable failure signals, then removed its infrastructure.


## M5 — How do we know the AI got the invoice right?

The extraction model can return valid JSON with correct arithmetic but an
incorrect vendor, invoice number or other field. M5 gives the same Bedrock
prompt eight synthetic documents with known answers. Five must match every
expected field, including all line items; three intentionally invalid inputs
must fail for the expected validation reason. This is deterministic comparison
against labels rather than another LLM judging an answer. The owner can run it
from WSL or AWS CloudShell using at most eight live model calls, no deployment
or cleanup.

The first completed live run passed six out of eight. The model forgot the
only line item on a zero-tax invoice, and invented USD on another invoice
that had no currency at all. The first was caught by the validator; the
second initially slipped through. We changed the shared prompt to retain
every printed item and added a Python check requiring explicit, consistent
currency evidence in the source. The same benchmark then passed eight out
of eight, including 64/64 normalized fields across five valid documents and
correct review reasons for all three invalid documents.

The [M5 guide](m5/README.md) explains the gates and exact commands; the
[passing report](evidence/m5-live-pass.json) preserves the synthetic responses.
This is a small development dataset, not general-purpose 100% accuracy.
Live extraction and local validation were verified; the revised worker was
not redeployed, and Textract remains unverified.
