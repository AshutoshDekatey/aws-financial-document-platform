# M5 initial owner run — blocked by CLI errors

Owner-reported acceptance on commit `7335c56bcf62ada39adb198187d202135c3189dc`:

- Status: FAIL, 0/8 cases passed; all eight cases reported `ERROR` with `Bedrock CLI failed: CLI_ERROR`.
- Model ID: `amazon.nova-micro-v1:0`; region `us-east-1`.
- Dataset SHA-256: `742f20b53e5de2b558f6cfaf586578739d69ef3d1f082897d5fe0785519ff7b2`.
- Prompt SHA-256: `006679b57aed80d2b858400bc13ebbd4ed23c6b4d77ae11474ef7e10ce91c6e5`.
- Eight CLI invocation attempts (original marker called these `live_calls`); zero usable model responses, no model usage reported. Whether a request reached Bedrock or incurred cost is unknown.
- Original marker counted 0/64 compared fields, but no actual extracted fields were available. Model accuracy is **unmeasured**, not 0%.
- No deployed resources created; workflow and OCR not retested.
- Root cause not established: the original wrapper suppressed the actual CLI message. Corrected runner diagnostics and explicit CLI arguments must be tested by the owner.
