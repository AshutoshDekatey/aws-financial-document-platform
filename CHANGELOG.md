# Changelog

## 0.3.2 — M5 live acceptance passed (2026-12-31)

- Owner completed the revised live Nova Micro benchmark in AWS CloudShell: 8/8 cases, 5/5 exact positive documents, 64/64 normalized fields, and 3/3 reason-specific invalid reviews.
- Retained the unchanged fixture dataset, revised prompt fingerprint, original failing baseline, and full synthetic passing report. Offline replay of the supplied model responses reproduced all scoring and stage outputs.
- M1–M4 remain independently live-verified in text-only scope on the earlier worker; M5 did not provision resources, redeploy the corrected Lambda, retest the full workflow or verify OCR.

## 0.3.2 — M5 live baseline and source-currency correction (retest pending)

- Owner completed all eight live Nova Micro calls in CloudShell: 6/8 cases,
  4/5 exact positives, 2/3 expected reviews, 52/64 normalized fields; gate FAIL.
- Ground currency in explicit, consistent source ISO codes, rejecting the
  observed false acceptance of invented USD. Clarify the shared extraction
  prompt to retain every printed line item, including zero-tax invoices.
- Preserve the original baseline and unchanged fixtures/gates. Four added
  regressions; 83 offline tests pass in unittest and pytest. Revised live
  evaluation and native worker redeployment are not yet verified.

## 0.3.1 — M5 extraction evaluation (live acceptance pending)

- Add eight synthetic invoice fixtures and exact normalized field scoring
  using the real M2 extraction/validation functions and bounded Bedrock CLI
  transport; no Terraform or other AWS services are invoked by the evaluator.
- Require 5/5 exact positive cases including an untrusted footer, and 3/3
  invalid cases with expected validation reasons. A model or transport error
  does not count as correct review routing.
- Add eight credential-free tests; all 76 platform_v03 tests passed via both
  unittest and pytest. The live API benchmark is pending owner verification.
- Initial owner run returned CLI_ERROR on all eight attempts and no usable
  model outputs. Corrected the runner to use explicit Converse CLI arguments,
  check STS/local CLI shape, preserve bounded diagnostics, stop on the first
  operational error, and report null accuracy for incomplete runs. 79 tests
  passed via unittest and pytest; corrected live acceptance remains pending.

## 0.3.0 — All four milestones live verified (2026-12-31)

- Owner live M4 recovery and acceptance passed: Glue SUCCEEDED/FAILED/SUCCEEDED; input counts 1, 2, 2 without bookmark reset; exact three curated objects and reconciled USD/EUR totals; baseline unchanged.
- Observed actual Glue fault log, custom metric, Glue and worker-error alarm transitions, 15 Lambda invocations, one Lambda error, four successful workflows, three configured alarms and five dashboard widgets.
- All 16 scoped cleanup checks passed; 44 Terraform resources destroyed. Both CI workflows passed for the tested correction revision (68 platform_v03 offline tests plus Terraform validation).
- Completed the end-to-end ELI5 guide, milestone evidence and scope reconciliation. Textract OCR remains unverified; delivery remains owner-approved, and no production scale or exact-once model invocation claims are made.


## 0.3.0 — M4 bookmark verification correction (2026-12-30)

- Owner run confirmed baseline native Glue, actual review routing, expected post-publication failure with fault journal, and all 16 cleanup checks. Recovery and monitoring acceptance were not reached.
- Replaced the unsupported equality assumption on opaque Glue bookmark payload and run ID with diagnostic change flags. The recovery still must re-read exactly the two new document IDs without a bookmark reset; incorrect source selection fails acceptance.
- Added a separate `M4_RECOVERY` marker before monitoring, and two offline regressions covering changed metadata and rejection of wrong source IDs. 68 platform_v03 tests passed locally; previous GitHub Actions Terraform and SAM checks passed. Corrected live acceptance remains pending.


## 0.3.0 — M4 implemented, live verification pending (2026-12-30)

- Add a Terraform monitoring overlay with CloudWatch log metric filter, three alarms and an operations dashboard.
- Exercise real M2 workflow retry and SQS review; deliberately fail native Glue after one new publication and before bookmark commit, then recover both new documents without resetting the bookmark.
- Require exact Athena totals, canonical key/ETag checks, IAM status API checks, actual CloudWatch logs, native metrics, log-derived custom metric, real alarm transitions and scoped resource absence.
- Add credential-free GitHub Actions tests and Terraform validation. Deployment remains owner-approved with no AWS credentials in CI.
- 66 platform_v03 Python offline tests passed. Terraform provider validation, GitHub Actions and live M4 execution await verification.


## 0.3.0 — M3 live AWS acceptance passed (2026-12-30)

- Owner verified three real native Glue runs with source counts 2, 1, 3; native bookmark, untouched older files, replay-safe curated objects, Athena reconciliation, two catalog partitions and IAM HTTP API checks passed.
- All 13 scoped cleanup checks passed; Textract remains unverified.


## 0.3.0 — M3 implemented, live AWS verification pending (2026-12-30)

- Reuse native text-only M2 events to create actual Bedrock-validated source records; no simulated extraction outputs.
- Provision Glue 5.0 Spark ETL, native bookmarks, partitioned Parquet, Glue Catalog, Athena workgroup and IAM-authenticated read-only HTTP API via Terraform.
- Added exact incremental/replay acceptance, minor-unit reconciliation, API authorization checks and scoped teardown.
- 54 Python offline tests passed. Native Terraform/provider validation, Glue execution, Athena and API acceptance are pending owner execution.

## 0.3.0 — M2 account-compatible OCR-disabled acceptance (2026-12-30)

- Recorded partial live M2 evidence: 21 resources applied and destroyed; first text invoice accepted; Textract subscription blocked the full test.
- Added explicit --text-only mode with no Textract client or runtime permission, live image review, two real text invoices, and scoped acceptance evidence.
- 42 offline tests passed. Full Textract acceptance remains blocked; text-only live acceptance and destruction of 21 resources passed.

## 0.3.0 — M2 implemented, live AWS verification pending (2026-12-30)

- Added a separate disposable Terraform root for EventBridge, Standard Step Functions, Lambda, DynamoDB, SQS review/delivery DLQ, S3 and IAM.
- Added immutable ETag-pinned ingestion, atomic content claims, Textract raster OCR, direct Nova Micro Converse, strict financial validation and replay-safe results.
- Added native ASL and regional model preflight, controlled transient retry, five actual-event cases, manual replay, scoped cleanup and exact resource absence audit.
- 39 offline tests passed, including M1. Terraform/provider validation and live M2 service acceptance remain pending owner execution.

## 0.3.0 — M1 live AWS acceptance passed (2026-12-30)

- Added an isolated Terraform sandbox (encrypted/private S3, scoped IAM, Lambda, log group).
- Added bounded UTF-8 intake and atomic SHA-256 receipt deduplication.
- Added owner-run, account-checked plan/apply, five-invocation acceptance and scoped teardown with explicit absence checks.
- 18 offline tests passed; owner verified Terraform validation, all five live Lambda invocations, and complete destruction of eight resources.
- Preserved the v0.1 and v0.2 SAM implementations.

## 0.2.0 — pending live acceptance

- Added EventBridge, Standard Step Functions, Textract image OCR, Pydantic and DynamoDB deduplication.
- Added SQS review and delivery queues, bounded retries and CloudWatch alarms.
- Added browser deployment packaging, eight-case acceptance and account-checked teardown.
- Kept the v0.1 template, handler and test coverage.

## Unreleased — AWS-first deployment workflow

- Made real AWS deployment and live acceptance the primary README workflow.
- Added CloudShell setup, regional model/access prerequisites, troubleshooting,
  illustrative cost estimates, live verification and complete cleanup guides.
- Added opt-in account-checked live verification and version-aware cleanup scripts.
- Selected Amazon Nova Micro as the low-cost default direct Bedrock model.
- Added source references to error records for live event/output correlation.
- Added offline safety tests for live scripts. Real AWS execution remains unverified.

## 0.1.0 — 2026-11-04

- Added text invoice processing with S3 events, Lambda and Bedrock Converse.
- Added strict financial validation and traceable S3 error/output records.
- Added SAM infrastructure, synthetic fixtures, mocked tests and operational docs.
- AWS deployment verification is not performed as part of local implementation.
