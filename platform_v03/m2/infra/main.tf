locals {
  name = "adp-m2-${var.run_id}"
}

resource "aws_s3_bucket" "documents" {
  bucket        = local.name
  force_destroy = true # Only run-specific, synthetic sandbox data.
}

resource "aws_s3_bucket_ownership_controls" "documents" {
  bucket = aws_s3_bucket.documents.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_public_access_block" "documents" {
  bucket                  = aws_s3_bucket.documents.id
  block_public_acls       = true
  ignore_public_acls      = true
  block_public_policy     = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "documents" {
  bucket = aws_s3_bucket.documents.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

# Only create new incoming keys. Source bytes are pinned by the event ETag.
resource "aws_s3_bucket_policy" "immutable_input" {
  bucket = aws_s3_bucket.documents.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "RequireConditionalIncomingWrites"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:PutObject"
        Resource  = "${aws_s3_bucket.documents.arn}/incoming/*"
        Condition = { Null = { "s3:if-none-match" = "true" } }
      },
      {
        Sid       = "RequireTLS"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [aws_s3_bucket.documents.arn, "${aws_s3_bucket.documents.arn}/*"]
        Condition = { Bool = { "aws:SecureTransport" = "false" } }
      }
    ]
  })
  depends_on = [aws_s3_bucket_public_access_block.documents]
}

variable "model_id" {
  type    = string
  default = "amazon.nova-micro-v1:0"
  validation {
    condition     = var.model_id == "amazon.nova-micro-v1:0"
    error_message = "M2 is verified against the direct regional Nova Micro model only."
  }
}

variable "ocr_enabled" {
  type    = bool
  default = true
}

resource "aws_dynamodb_table" "documents" {
  name         = local.name
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "document_id"
  attribute {
    name = "document_id"
    type = "S"
  }
  deletion_protection_enabled = false
}

resource "aws_sqs_queue" "review" {
  name                      = "${local.name}-review.fifo"
  fifo_queue                = true
  content_based_deduplication = false
  sqs_managed_sse_enabled   = true
  message_retention_seconds = 86400
}

resource "aws_sqs_queue" "delivery" {
  name                      = "${local.name}-delivery"
  sqs_managed_sse_enabled   = true
  message_retention_seconds = 86400
}

resource "aws_cloudwatch_log_group" "worker" {
  name              = "/aws/lambda/${local.name}"
  retention_in_days = 3
}

resource "aws_iam_role" "worker" {
  name = "${local.name}-worker"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = "sts:AssumeRole", Principal = { Service = "lambda.amazonaws.com" } }]
  })
}

resource "aws_iam_role_policy" "worker" {
  name = "worker-only"
  role = aws_iam_role.worker.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      { Effect = "Allow", Action = ["s3:ListBucket"], Resource = aws_s3_bucket.documents.arn },
      { Effect = "Allow", Action = ["s3:GetObject"], Resource = ["${aws_s3_bucket.documents.arn}/incoming/*", "${aws_s3_bucket.documents.arn}/work/*", "${aws_s3_bucket.documents.arn}/validated/*"] },
      { Effect = "Allow", Action = ["s3:PutObject"], Resource = ["${aws_s3_bucket.documents.arn}/work/*", "${aws_s3_bucket.documents.arn}/validated/*"] },
      { Effect = "Allow", Action = ["dynamodb:PutItem", "dynamodb:GetItem", "dynamodb:UpdateItem"], Resource = aws_dynamodb_table.documents.arn },
      { Effect = "Allow", Action = ["bedrock:InvokeModel"], Resource = "arn:aws:bedrock:${var.aws_region}::foundation-model/${var.model_id}" },
      { Effect = "Allow", Action = ["sqs:SendMessage"], Resource = aws_sqs_queue.review.arn },
      { Effect = "Allow", Action = ["logs:CreateLogStream", "logs:PutLogEvents"], Resource = "${aws_cloudwatch_log_group.worker.arn}:*" }
    ], var.ocr_enabled ? [{ Effect = "Allow", Action = ["textract:DetectDocumentText"], Resource = "*" }] : [])
  })
}

data "archive_file" "worker" {
  type        = "zip"
  source_dir  = "${path.module}/lambda"
  output_path = "${path.module}/lambda.zip"
}

resource "aws_lambda_function" "worker" {
  function_name    = local.name
  role             = aws_iam_role.worker.arn
  runtime          = "python3.12"
  handler          = "worker.lambda_handler"
  filename         = data.archive_file.worker.output_path
  source_code_hash = data.archive_file.worker.output_base64sha256
  memory_size      = 256
  timeout          = 60

  environment {
    variables = {
      DOCUMENT_BUCKET = aws_s3_bucket.documents.id
      DOCUMENT_TABLE  = aws_dynamodb_table.documents.name
      REVIEW_QUEUE    = aws_sqs_queue.review.url
      MODEL_ID        = var.model_id
      OCR_ENABLED     = var.ocr_enabled ? "1" : "0"
      # Dedicated synthetic retry test; not intended for production deployment.
      DEMO_RETRY      = "1"
    }
  }
  depends_on = [aws_iam_role_policy.worker, aws_cloudwatch_log_group.worker,
    aws_s3_bucket_policy.immutable_input, aws_s3_bucket_ownership_controls.documents,
    aws_s3_bucket_server_side_encryption_configuration.documents]
}

resource "aws_iam_role" "workflow" {
  name = "${local.name}-workflow"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = "sts:AssumeRole", Principal = { Service = "states.amazonaws.com" },
      Condition = { StringEquals = { "aws:SourceAccount" = var.account_id } } }]
  })
}

resource "aws_iam_role_policy" "workflow" {
  name = "invoke-worker"
  role = aws_iam_role.workflow.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = "lambda:InvokeFunction", Resource = aws_lambda_function.worker.arn }]
  })
}

resource "aws_sfn_state_machine" "documents" {
  name       = local.name
  type       = "STANDARD"
  role_arn   = aws_iam_role.workflow.arn
  definition = templatefile("${path.module}/workflow.asl.json", { worker_arn = aws_lambda_function.worker.arn })
  depends_on = [aws_iam_role_policy.workflow]
}

resource "aws_cloudwatch_event_rule" "incoming" {
  name = local.name
  event_pattern = jsonencode({
    source        = ["aws.s3"]
    "detail-type" = ["Object Created"]
    detail = {
      bucket = { name = [aws_s3_bucket.documents.id] }
      object = { key = [{ prefix = "incoming/" }] }
    }
  })
}

resource "aws_iam_role" "delivery" {
  name = "${local.name}-delivery"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = "sts:AssumeRole", Principal = { Service = "events.amazonaws.com" },
      Condition = { StringEquals = { "aws:SourceAccount" = var.account_id }, ArnEquals = { "aws:SourceArn" = aws_cloudwatch_event_rule.incoming.arn } } }]
  })
}

resource "aws_iam_role_policy" "delivery" {
  name = "start-workflow"
  role = aws_iam_role.delivery.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = "states:StartExecution", Resource = aws_sfn_state_machine.documents.arn }]
  })
}

resource "aws_sqs_queue_policy" "delivery" {
  queue_url = aws_sqs_queue.delivery.url
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "events.amazonaws.com" }
      Action    = "sqs:SendMessage"
      Resource  = aws_sqs_queue.delivery.arn
      Condition = { ArnEquals = { "aws:SourceArn" = aws_cloudwatch_event_rule.incoming.arn } }
    }]
  })
}

resource "aws_cloudwatch_event_target" "workflow" {
  rule      = aws_cloudwatch_event_rule.incoming.name
  target_id = "documents"
  arn       = aws_sfn_state_machine.documents.arn
  role_arn  = aws_iam_role.delivery.arn
  retry_policy {
    maximum_event_age_in_seconds = 120
    maximum_retry_attempts       = 2
  }
  dead_letter_config {
    arn = aws_sqs_queue.delivery.arn
  }
  depends_on = [aws_iam_role_policy.delivery, aws_sqs_queue_policy.delivery]
}

resource "aws_s3_bucket_notification" "events" {
  bucket      = aws_s3_bucket.documents.id
  eventbridge = true
  depends_on  = [aws_cloudwatch_event_target.workflow]
}

output "bucket_name" {
  value = aws_s3_bucket.documents.id
}

output "state_machine_arn" {
  value = aws_sfn_state_machine.documents.arn
}

output "table_name" {
  value = aws_dynamodb_table.documents.name
}

output "review_url" {
  value = aws_sqs_queue.review.url
}

output "delivery_url" {
  value = aws_sqs_queue.delivery.url
}
