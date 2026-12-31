# AWS Cloud-Native Data & AI Platform (v0.3)

An insurance/financial-document processing platform: upload a synthetic document,
extract structured financial fields, validate them, transform accepted data into
queryable datasets, and expose operational status. No payment execution or real
customer documents.

This is a distinct Terraform implementation; the earlier SAM v0.1 and v0.2
implementations remain intact.

**Completed: M1–M4 live-verified in AWS, text-only scope, and M5 passed the separate live Bedrock extraction benchmark (2026-12-31).** Native Textract is implemented but not verified. GitHub Actions Python/Terraform checks passed; delivery is owner-approved.

[Start here: ELI5 end-to-end walkthrough](ELI5.md) · [Final M4 live evidence](evidence/m4.md) · [M5 live evidence](evidence/m5-live-pass.json)

## Roadmap and gates

| Milestone | Capability | Acceptance before moving on |
|---|---|---|
| M1 (live verified) | Terraform, IAM, S3, Lambda | Real upload/invoke, immutable receipt, rejection, cleanup |
| M2 ([live verified — text-only; Textract blocked](m2/README.md)) | EventBridge, Step Functions, Textract, Bedrock, DynamoDB, SQS | Automatic trigger, live extraction, validation, duplicate/review routing |
| M3 ([live verified — text-only](m3/README.md)) | Glue PySpark, Glue bookmarks, Data Catalog, Athena, API Gateway | Incremental Parquet/SQL, status API, replay |
| M4 ([live verified — text-only](m4/README.md)) | CloudWatch, CI/CD, recovery, teardown | Metrics/alarms, delivery checks, fault recovery, cleanup audit |
| M5 ([live eval PASS — 8/8](m5/README.md)) | Bedrock extraction evaluation, golden fixtures, field-level accuracy | Five exact positive cases (64/64 fields) and three reason-specific invalid cases; no deployment |

The verified text-only flow (optional, unverified OCR shown as a dashed branch):
```mermaid
flowchart LR
    S3[S3 incoming] --> E[EventBridge]
    E --> SF[Step Functions]
    SF --> L[Lambda]
    L -. optional OCR, not live verified .-> T[Textract]
    L --> B[Bedrock]
    SF --> D[DynamoDB status]
    SF --> R[S3 validated]
    SF --> Q[SQS review]
    R --> G[Glue PySpark]
    G --> P[S3 curated Parquet]
    G --> C[Glue Data Catalog]
    C --> A[Athena]
    P --> A
    D --> API[API Gateway and Lambda]
    L --> CW[CloudWatch logs and metrics]
    G --> CW
    CW --> AL[Alarms and dashboard]
```
M1 deliberately uses a direct synchronous Lambda invocation; its acceptance receipt is not extracted invoice data. M2 implements the real EventBridge workflow, with [its own runbook and live acceptance](m2/README.md).

## M3: live verified

[Runbook and acceptance checks](m3/README.md). M3 reuses the live text-only M2 workflow, then runs native Glue PySpark, Athena queries and an IAM-authenticated status API. Owner live acceptance and all 13 cleanup checks passed. See [M3 evidence](evidence/m3.md).

## M4: live verified

[Operational reliability runbook](m4/README.md): fail a real Glue run after partial publication, prove the effective checkpoint by exact source selection, recover without a reset, reconcile Athena, and verify real CloudWatch metrics and alarms. GitHub Actions runs credential-free checks; deployment is still owner-approved. Live recovery, acceptance and all 16 cleanup checks passed; 44 Terraform resources destroyed. See [M4 evidence](evidence/m4.md).

## M5: live extraction quality verified

[Evaluation runbook](m5/README.md): owner invoked real Bedrock Nova Micro from AWS CloudShell and ran the shared M2 stage functions locally against eight synthetic invoices. The unchanged dataset improved from 6/8 to 8/8 after prompt and source-currency validation corrections. All five positives matched every normalized field (64/64); all three negatives reached review for the intended reason. [Baseline](evidence/m5-live-baseline.json) · [Final evidence](evidence/m5-live-pass.json). This was not a repeat of native AWS integration acceptance, and OCR remains unverified.

## M1: run from WSL

You need an authorized AWS sandbox account, AWS CLI v2, Terraform >= 1.6 and
Python 3.12. AWS resources execute in AWS; WSL only provisions and tests them.
No EC2, Docker, or local emulation is needed.

Install missing tools using their official Linux instructions:
- [AWS CLI v2](https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html)
- [Terraform](https://developer.hashicorp.com/terraform/install)

Use your existing AWS CLI profile or an authorized IAM Identity Center (SSO) profile.
For SSO, run `aws sso login --profile YOUR_PROFILE` and
`export AWS_PROFILE=YOUR_PROFILE` (replace YOUR_PROFILE with its actual name).
Never commit credentials, state, plans, or real documents. Do not use the root account.

From the **repository root**:
```bash
python3 -m unittest discover -s platform_v03/tests -v
python3 platform_v03/scripts/m1.py preflight --region us-east-1
python3 platform_v03/scripts/m1.py run --region us-east-1
```

The last command:
1. Creates a private, randomly named local run directory with independent state.
2. Runs Terraform init, validate, and plan; review the exact account, region and resources.
3. Waits for you to type APPLY; until then no resources are provisioned.
4. Provisions the sandbox, uploads four synthetic objects, invokes Lambda five times,
   reads the receipt and confirms S3 encryption and public-access blocks.
5. Emits `M1_ACCEPTANCE` only if all live assertions pass.
6. Destroys the test stack, including the synthetic objects, then checks exact-name
   resource absence and empty Terraform state. Emits `M1_CLEANUP` on a completed audit.

AWS charges may apply; this milestone creates only S3, Lambda, IAM and one
three-day CloudWatch log group. It makes **no Bedrock, Glue or Textract calls**.
There are no recurring schedules, network gateways or provisioned servers.
See [AWS pricing](https://aws.amazon.com/pricing/) before applying. Cleanup
normally runs even on partial apply or failed acceptance; loss of process,
network access or permission may require manual retry. Never delete the run
directory before successful cleanup.

Optional: use `--keep` only if you intend to inspect the sandbox in the console.
To delete a retained or partially created stack, use its exact printed run ID:

```bash
python3 platform_v03/scripts/m1.py cleanup YOUR_RUN_ID
```

Restore the original AWS account credentials, review the named stack and type
DESTROY. The runner refuses account changes and only works on its own run state.
If cleanup cannot prove resource absence (including AccessDenied), it will not
claim PASS. Inspect the named resources in the AWS console and retry.
State, plans, provider lock files and synthetic evidence remain locally under
`platform_v03/.runs/<run_id>/`; they are not uploaded to GitHub.

## Understanding M1

- S3 is the filing cabinet. The function can read only `incoming/*` and write
  only `receipts/*`; only the operator/test runner uploads source files.
- IAM is the access contract. Terraform creates a run-specific Lambda execution
  role with no S3 delete permission and no broad AWS managed policies.
- Lambda checks the key, maximum 64 KiB, non-empty UTF-8 bytes. It writes the
  receipt using a SHA-256 content key and an atomic S3 conditional create.
- If the same bytes arrive under the same or a different object key, S3 refuses
  replacement. The function returns DUPLICATE. This is safer than checking if a
  key exists and then writing it in two independent requests.
- This is file-content idempotency, not business duplicate detection. New bytes
  get a new receipt. Only plain text with simple filenames is included in M1;
  richer document support and financial schema validation are planned for M2.
- CloudWatch logs contain intake status, not invoice contents.

For the conditional-write semantics, see [S3 conditional writes](https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes.html).

## Access troubleshooting

Preflight checks credential validity and the installed CLI versions, **not**
the right to create/delete AWS resources. If a permission error occurs, capture
the service/action and error text (redact account IDs and credentials). A
sandbox administrator needs to allow the scoped create/read/update/delete
actions for the resources above and `iam:PassRole` for the run-specific Lambda
execution role. Permission boundaries, SCPs or account restrictions may still
block these operations. Do not grant broad administrator permissions as a
workaround.

If you get no Terraform provider downloads, ensure WSL has access to HashiCorp's
registry. Terraform versions and providers are constrained; each run records
the exact selected provider versions in its own lock file.

## Evidence status

- Python offline tests exercise validation, replay, conditional insertion,
  conflict retry and permission error propagation with an in-memory S3 fake.
- Terraform init, validate, plan, apply, acceptance and teardown passed in the
  owner's AWS account on 2026-12-30. See [M1 evidence](evidence/m1.md).
  The earlier SAM files were not changed.
- Share only the `M1_ACCEPTANCE=` and `M1_CLEANUP=` markers, or the redacted
  error output. Both passed during the owner test. M2 passed the complete explicitly text-only live acceptance and cleanup; see [evidence](evidence/m2-text-only.md). Textract remains blocked and unverified.

- M3 and M4 live acceptance and cleanup passed; see [M3](evidence/m3.md) and [M4](evidence/m4.md). The corrected 68-test CI and Terraform validation passed on the tested revision.
