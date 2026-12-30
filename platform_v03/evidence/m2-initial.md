# M2 initial live test — 2026-12-30

Source: owner-provided terminal log, reviewed in ChatGPT. Account identifiers,
resource IDs, request IDs and raw logs are not retained here.

- Terraform apply: 21 added, 0 changed, 0 destroyed.
- S3 EventBridge notification propagation wait completed.
- Native execution for synthetic text invoice `incoming/retry.txt` returned
  ACCEPTED with `ocr_used: false` and model `amazon.nova-micro-v1:0`.
- Runner advanced past the native controlled-retry and immutable-input
  assertions before attempting the image invoice.
- Image execution failed during the Textract DetectDocumentText call:
  `SubscriptionRequiredException: The AWS Access Key Id needs a subscription
  for the service`. Step Functions routed the exception to the operational
  failure path. Full M2 acceptance did not complete.
- Terraform destroyed all 21 resources and the cleanup marker passed:

```json
{"checks":{"dynamodb_absent":true,"lambda_absent":true,"logs_absent":true,"queues_absent":true,"roles_absent":true,"rule_absent":true,"s3_absent":true,"state_empty":true,"workflow_absent":true},"status":"PASS"}
```

AWS lists Textract's free trial under the Paid account plan:
https://aws.amazon.com/free/ai/. Do not interpret this evidence as a
successful live Textract invocation. The explicit text-only test is a
separate acceptance scope; remaining negative, duplicate, replay, and queue
assertions must still pass.
