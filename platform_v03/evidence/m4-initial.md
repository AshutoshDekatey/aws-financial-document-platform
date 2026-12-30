# M4 initial live attempt — partial evidence, not acceptance

Owner-provided terminal output (2026-12-30); implementation commit `4e48da535db362dfa869cc60c5b3e87a6f1fef22`.

- Baseline Glue job SUCCEEDED and Athena returned USD one invoice, subtotal 3000, tax 300, total 3300 minor units.
- Two additional native invoice events were accepted, and unsupported CSV was routed for review.
- The intentionally failed Glue job returned FAILED, with a fault journal showing two input records and phase `AFTER_PUBLISH_BEFORE_BOOKMARK`.
- The verifier reached the equality check comparing the opaque bookmark payload and run ID. That assertion raised `Failed Glue job advanced the committed bookmark`. The output does not identify which field changed, nor demonstrate that the effective checkpoint advanced. Normal recovery and CloudWatch acceptance were not reached.
- All scoped cleanup checks passed.

```json
{"checks":{"alarms_absent":true,"api_absent":true,"athena_absent":true,"catalog_absent":true,"dashboard_absent":true,"dynamodb_absent":true,"glue_job_absent":true,"lambdas_absent":true,"logs_absent":true,"metric_filter_group_absent":true,"queues_absent":true,"roles_absent":true,"rule_absent":true,"s3_absent":true,"state_empty":true,"workflow_absent":true},"status":"PASS"}
```

The corrected acceptance measures actual input IDs after the failure, without resetting the bookmark, and retains all reconciliation and CloudWatch gates. The prior run is **not** a full M4 pass.
