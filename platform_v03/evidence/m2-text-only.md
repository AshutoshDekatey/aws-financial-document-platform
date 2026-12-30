# M2 live acceptance — text-only scope (2026-12-30)

Source: owner-reported terminal markers. Live Textract was blocked by the AWS
account entitlement in the first run; see [initial evidence](m2-initial.md).
The subsequent explicitly selected text-only test passed. Images were routed to
SQS human review and Bedrock processed actual text, not image OCR.

```json
{"accepted_documents":2,"bedrock_tokens":[{"input_tokens":277,"output_tokens":135},{"input_tokens":276,"output_tokens":135},{"input_tokens":276,"output_tokens":135}],"bedrock_usage_records":3,"controlled_retry_verified":true,"ddb_rows":5,"delivery_dlq_configured_empty":true,"duplicate_executions_checked":2,"image_review_verified":true,"immutable_input_verified":true,"manual_replay_cases":1,"mode":"LIVE_AWS_TEXT_ONLY","native_event_cases":6,"review_queue_messages_verified":3,"review_required":3,"status":"PASS","textract_verified":false}
```

All 21 Terraform resources destroyed:

```json
{"checks":{"dynamodb_absent":true,"lambda_absent":true,"logs_absent":true,"queues_absent":true,"roles_absent":true,"rule_absent":true,"s3_absent":true,"state_empty":true,"workflow_absent":true},"status":"PASS"}
```

M2 is complete for the text-only scope. The native Textract implementation
exists but is not live-verified and must not be represented as such.
