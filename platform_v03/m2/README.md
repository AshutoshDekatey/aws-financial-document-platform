# M2: Event-driven financial-document workflow

M1 proved Terraform, IAM, S3 and Lambda in AWS. M2 starts a fresh disposable
Terraform sandbox using those principles, now with a real managed-service
workflow. The M1 implementation and live evidence are preserved.

## ELI5

Imagine a small invoice-processing department. S3 is its inbox. EventBridge is
the notification service that sees a new file, while Step Functions is the
supervisor following a flowchart. Lambda does each job. DynamoDB records the
document fingerprint and ownership of processing. Textract reads image text;
Bedrock turns that text into a candidate invoice. Python checks the numbers
and strict schema before the file reaches the accepted-data cabinet. SQS
holds human-review requests. Nobody pays an invoice or authorizes a transaction.

```mermaid
flowchart TD
    S[S3 incoming] --> E[EventBridge rule]
    E --> F[Standard Step Functions]
    E -. delivery failures .-> DLQ[Standard SQS DLQ]
    F --> C[Lambda claim]
    C --> D[DynamoDB content fingerprint]
    C -->|new| N[Read text or Textract OCR]
    C -->|existing| X[Duplicate or in flight]
    N --> B[Bedrock Nova Micro Converse]
    B --> V[Python Decimal and schema validation]
    V -->|pass| G[S3 validated JSON]
    V -->|business rejection| R[FIFO SQS review]
    N -->|unsupported or invalid| R
    C -->|unsupported| R
    G --> D
    R --> D
    F -. operational exception .-> R
```

Each Lambda task is a distinct Step Functions state with native bounded retries
and error routing. Input storage is immutable by conditional-write policy;
the event ETag pins the read to the notified object. Supported content is
claimed by SHA-256 atomically in DynamoDB. Unsupported/oversized files use a
separate source-identity hash so a wrong extension cannot poison a later valid
upload. The Lambda role cannot delete source files; the disposable stack owner
can delete them during cleanup. The worker stages normalized text and candidate
JSON in S3; only compact metadata travels between states.

This milestone does not yet use S3 versioning or automatic processing-lease
recovery; an overwritten/deleted source fails closed instead of silently
processing different bytes. Concurrent duplicate events return IN_FLIGHT while
one owner processes; terminal replays return DUPLICATE. A stuck processing
owner requires operator investigation/recovery; automatic claim-lease recovery
remains outside the verified M4 Glue recovery scope. External AI calls are not guaranteed exactly
once if a call succeeds before its artifact is committed; normal duplicates
skip the AI task, and stored candidate artifacts avoid repeated calls.

Review message IDs are deterministic and FIFO deduplication protects retries
within the SQS five-minute window; consumers must still be idempotent.
The EventBridge DLQ is separate from business review and configured/checked
empty here; a forced EventBridge delivery failure and DLQ replay drill are
not part of the verified M4 Glue recovery scope. The JSON
contract is a bounded invoice schema, not general financial document
understanding. Source-label checks compare explicitly labeled monetary values,
and Decimal validates all arithmetic. They do not guarantee arbitrary LLM
claims are grounded; this is a synthetic demonstration, not payment approval.

## Run on WSL

From the repository root, with your existing authorized AWS CLI profile:

```bash
python3 -m unittest discover -s platform_v03/tests -v
python3 platform_v03/scripts/m2.py preflight --region us-east-1
python3 platform_v03/scripts/m2.py run --region us-east-1
```

Preflight checks authentication, direct Amazon Nova Micro regional/model
authorization and native Step Functions ASL syntax. It performs no model
inference and provisions nothing. Write permissions and billing plan access
still require live verification. Do not upgrade a Free plan or enable unrelated
services if a service is unavailable; report the exact redacted error.
Use a dedicated authorized non-root deployment identity where feasible;
the runtime roles are separately scoped. Use temporary CLI credentials and
never share secrets. If your prior temporary credentials expired, refresh
the named login profile and restore the Terraform credential-process profile.

Review the Terraform plan and type APPLY to authorize creation, synthetic
uploads, Bedrock/Textract calls and scoped cleanup. AWS documents approximately
five minutes for S3 EventBridge notification activation, so the runner waits
310 seconds after provisioning before uploading. Expected run length includes
that wait plus provisioning, the actual workflow executions and deletion.

### Account-compatible text-only mode

The first live run on 2026-12-30 provisioned and destroyed all 21 resources,
accepted the first text invoice, then encountered Textract
`SubscriptionRequiredException` during the image workflow. This is an account
service entitlement restriction, not a verified OCR failure in the image or
code. See [partial live evidence](../evidence/m2-initial.md).

For an account without Textract access, explicitly select:

```bash
python3 platform_v03/scripts/m2.py run --region us-east-1 --text-only
```

The Lambda has no Textract permission or client in this mode. Images are routed
to SQS review with `OCR_DISABLED_BY_ACCOUNT` rather than sent to Bedrock or
silently accepted. A separate real text invoice provides the second accepted
document. All other acceptance checks remain mandatory. Expected scoped result:
`mode: LIVE_AWS_TEXT_ONLY`, `textract_verified: false`, six native events,
two accepted documents, three review messages, five DynamoDB records, three
live Bedrock usage records, and one manual replay. This is **not** a live
Textract verification; the original default full test remains available for an
authorized account. Do not upgrade the account simply to run this test.

### Live acceptance

| Case | Expected evidence |
|---|---|
| Unconditional upload and attempted overwrite | S3 rejects both |
| Text invoice | Correct invoice fields and integer minor amounts |
| Controlled retry before first inference | Step Functions history records TransientStageError and a successful extraction |
| Raster PNG invoice | Textract extracts invoice number, Bedrock usage recorded, correct amounts |
| Inconsistent printed totals | Review with source/financial arithmetic mismatch |
| Unsupported CSV | Review without entering Extract |
| Same document under different key | Actual EventBridge execution; duplicate; no Extract |
| Replay original event | Manual StartExecution using original S3 event; duplicate; no Extract |
| Status and results | 4 DynamoDB rows, 2 accepted JSON objects, 2 review messages |
| Delivery DLQ | Correct target DLQ ARN, no observed messages |

The runner extracts actual model token-usage metadata from the candidate
artifacts, confirms two accepted records against exact synthetic ground truth,
checks OCR output, consumes the two synthetic FIFO review messages and
confirms the accepted record remains unchanged after duplicates. Three
candidate usage records are evidence of live inference, not a promise about
the exact number of external invocations under every failure mode.

Expected markers: M2_ACCEPTANCE and M2_CLEANUP with status PASS.
If either preflight or an assertion fails, send the redacted error and cleanup
marker. Do not mark the milestone complete from local tests alone.

### Cleanup

Default: cleanup runs even if apply or acceptance fails. The runner disables
the exact run's EventBridge rule, stops its running workflow executions,
destroys its Terraform state and checks the exact resource names are absent.
Cloud resources have no provisioned compute or schedules; real inference,
OCR, orchestration, storage and other AWS requests may incur charges/consume
credits. The runner does not guarantee a price cap. Never delete local state
before successful teardown.

Optional --keep retains the stack to inspect it; you must clean it up manually:
```bash
python3 platform_v03/scripts/m2.py cleanup YOUR_RUN_ID
```

The run ID and local state path are printed before apply. Cleanup uses the
recorded account and region, refuses mismatches, and requires DESTROY. No raw
customer data, permanent credentials or account identifiers are committed.

### References

- [Bedrock Nova Micro model](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-amazon-nova-micro.html)
- [S3 EventBridge enablement](https://docs.aws.amazon.com/AmazonS3/latest/userguide/enable-event-notifications-eventbridge.html)
- [S3 conditional writes](https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes-enforce.html)
- [Textract text detection](https://docs.aws.amazon.com/textract/latest/APIReference/API_DetectDocumentText.html)
- [SQS FIFO deduplication](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/using-messagededuplicationid-property.html)

## Status

The owner verified the complete text-only acceptance and cleanup: six native events, one manual replay, two accepted documents, three review messages, three real Bedrock usage records and 21 destroyed resources. See [live evidence](../evidence/m2-text-only.md). Native Textract remains implemented but unverified because of account entitlement. No AWS deployment was made by ChatGPT.
