# M5 — Bedrock extraction quality evaluation

**Status: implemented and offline-tested; live owner acceptance pending.** M1–M4
are independently live-verified in text-only mode. This evaluation makes no
change to the operational extraction code or Terraform resources.

## ELI5

Imagine you have eight exam papers whose intended answers you already know.
Give the same extraction prompt used by the Lambda worker to Bedrock Nova
Micro, then check its answers against the answer key. Unlike an LLM-as-judge
score, vendor, invoice number, date, currency, line items and monetary totals
have objectively checkable answers. An arithmetically valid invoice can still
contain a wrong vendor or other fabricated field, so passing the production
validator alone is not sufficient.

Five synthetic positive cases have independently written expected invoices:
single-line USD, multi-line EUR, fractional quantity INR, zero-tax GBP, and a
CAD document with an untrusted instruction in its footer (must extract the
printed invoice, not obey the instruction). Three deliberately invalid cases
have missing date, inconsistent printed total, or missing currency. Each must
route to review for its specified validation reason, not merely produce an
API error or incomplete response. No real documents are used.

The evaluator imports the **actual M2 worker `extract` and `validate` functions**
and `finance.validate_invoice`. An in-memory stage adapter replaces only
persistence; an AWS CLI adapter invokes the same Bedrock Converse request,
model, prompt, temperature and token limit as the operational Lambda.
It does not run S3, Step Functions, Lambda, SQS, Glue, Athena, Textract or any
other deployed service. This is a text-extraction regression benchmark, not
another end-to-end integration test. No LLM judge or SageMaker training is
required for these exact-field checks.

## Gates

- Five of five positive documents must pass the worker validation and match
  every expected normalized field exactly (including line count and order).
- Quantity formatting differences such as `2` versus `2.0` are normalized;
  prices, amounts, subtotal, tax and total are compared as integer minor units.
  Missing and extra fields/line items are counted in the mismatch denominator.
- Three of three invalid documents must produce the specified validation
  reason. An operational/model error is not evidence of correct rejection.
- The overall gate fails on any mismatch, unexpected review or false acceptance.
- The report records counts, field accuracy, case mismatch paths, input/output
  token usage, dataset SHA-256 and extraction prompt SHA-256.

Eight cases are a small curated development set, not a representative or
statistically validated production dataset. Do not claim OCR quality, unseen
accuracy, or full workflow reliability based on this benchmark. No production
write or financial action is performed.

## Run in WSL from the repository root

```bash
git switch cloud-native-data-ai-v0.3
git pull --ff-only
python3 -m unittest discover -s platform_v03/tests -v
python3 platform_v03/scripts/m5.py
```

The final command prints `M5_EVAL_PREFLIGHT`, eight fixtures and zero live calls.
No AWS credentials or extra packages are needed for this preflight.

For the explicitly authorized live test, reuse the working AWS CLI v2 profile
and region from M2–M4. Do not use root credentials or paste credentials into chat.

```bash
aws sts get-caller-identity --query Account --output text
python3 platform_v03/scripts/m5.py --region us-east-1 --allow-live
```

Check the account privately. `--allow-live` authorizes up to eight potentially
billable Nova Micro Converse requests (maximum 1,000 output tokens each;
no application/API retries). No Terraform apply or persistent resources are
created, no cleanup command is necessary. Actual costs depend on the model
and region. Your IAM principal needs authorized Nova Micro invocation access.

Paste the `M5_EVAL_ACCEPTANCE` marker (whether PASS or FAIL). Expected PASS:
5/5 exact positive documents, 3/3 invalid reviewed, field accuracy 1.0, eight
live calls. The full synthetic report is stored locally at
`platform_v03/.runs/m5-eval/report.json`, already ignored by Git. It includes
candidate and normalized outputs for inspection. The compact marker omits
these verbose fields.

## Authoring verification

- 76 local `platform_v03` unittest tests passed (68 prior, 8 new).
- Fixture preflight passed with zero live calls. Scripted results run actual
  extraction/validation functions and test wrong-but-arithmetically-valid
  vendor, fabricated missing date, incomplete response, provider error,
  quantity equivalence, extra lines and strict call budget.
- No AWS service calls or deployment were made in authoring. Mock results
  are not live Bedrock accuracy evidence. Legacy SAM/Terraform files were
  unchanged and their full native validation was not rerun locally.
