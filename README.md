# AWS Intelligent Financial Document Pipeline

**New v0.3: [AWS Cloud-Native Data & AI Platform](platform_v03/README.md).** A Terraform-based platform with milestone-gated live verification. M1 (Terraform, S3, IAM and Lambda) passed live AWS acceptance and teardown. [M2](platform_v03/m2/README.md) passed the text-only live scope (EventBridge, Step Functions, Bedrock, DynamoDB, SQS); native Textract is blocked/unverified. [M3](platform_v03/m3/README.md) adds incremental Glue PySpark, Parquet, Athena and a status API; live text-only acceptance and scoped teardown passed. [M4](platform_v03/m4/README.md) passed controlled Glue failure recovery, real CloudWatch monitoring and complete teardown. **All four milestones are live verified within the text-only scope.** [Read the end-to-end ELI5 guide](platform_v03/ELI5.md) and [final M4 evidence](platform_v03/evidence/m4.md). The previous SAM-based v0.2 implementation is documented below.

**M5 extension:** [Bedrock extraction quality evaluation](platform_v03/m5/README.md) adds an eight-document exact-field benchmark with explicit invalid-document controls. The first completed live benchmark passed 6/8 cases (52/64 scored fields); the gate failed. After correcting the shared extraction prompt and currency validation, the owner verified **8/8 cases and 64/64 normalized fields** in AWS CloudShell using live Nova Micro calls. All 83 offline tests pass. See the [revised live evidence](platform_v03/evidence/m5-live-pass.json). The corrected worker was not redeployed; this benchmark verifies live extraction and local validation, not a repeat of M1–M4. No infrastructure was provisioned for M5.

## v0.2 (AWS SAM)

Upload a synthetic invoice or receipt to S3. EventBridge starts a Standard Step Functions execution that inspects the document, claims its content in DynamoDB, extracts fields with Bedrock Nova Micro, validates them with Pydantic and Decimal arithmetic, and writes validated JSON to S3. PNG and JPEG inputs go through Textract first. Failed documents go to an SQS review queue. EventBridge target delivery failures go to a separate dead-letter queue.

**Start with the [AWS Console walkthrough](docs/DEPLOY_VERIFY_DESTROY.md).** It covers browser-only deployment using two prepared files, eight sample uploads, live evidence collection, cleanup, and billing. It also includes an optional CloudShell/SAM workflow with automation.

| Reference | Details |
| --- | --- |
| [Architecture](docs/ARCHITECTURE.md) | Event flow, state transitions, idempotency and limitations |
| [Setup](docs/SETUP.md) | Tooling, access, source and console packaging |
| [Testing](docs/TESTING.md) | Offline checks and live acceptance criteria |
| [Evidence](docs/EVIDENCE.md) | Fixture hashes and a record for actual AWS results |
| [Costs](docs/COSTS.md) | One-time estimate and pricing assumptions |
| [Runbook](docs/RUNBOOK.md) | Review, retries and operator reprocessing |
| [Troubleshooting](docs/TROUBLESHOOTING.md) | Common setup and runtime problems |
| [Security](docs/SECURITY.md) | Data handling and IAM permissions |
| [Version history](CHANGELOG.md) | v0.2 changes and the [v0.1 deployment](docs/legacy-v0.1/deployment.md) |

Use a new stack name such as `finance-v02`. The original text-only pipeline and its scripts remain available with `template-v0.1.yaml`. This project uses synthetic data and has no payment execution. The legacy SAM v0.2 acceptance is distinct from the verified v0.3 Terraform path.
